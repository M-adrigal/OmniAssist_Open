"""可交互浏览器：CDP screencast + 鼠标/键盘/滚轮/导航。

与 BrowserPage 的 CDP 连接分开：那个连接是同步命令/响应，screencast 会有
持续事件，混在一起会把事件吃掉。这里用独立连接和专用事件线程。
"""
import base64
import json
import os
import queue
import threading

from agent.logger import get_logger

logger = get_logger("browser.live")

_MAX_FRAME = 8 * 1024 * 1024
_VIEW_W = 1440
_VIEW_H = 900


class CDPStream:
    def __init__(self, ws_url, on_event):
        from websockets.sync.client import connect
        # CDP 是本机回环连接，不依赖 WebSocket 层 ping 保活；交给 reader 线程
        # 感知断开。默认 keepalive 会在 Chrome/DevTools 忙时误报并丢掉实时画面。
        self.ws = connect(ws_url, open_timeout=10, max_size=_MAX_FRAME,
                          ping_interval=None)
        self._id = 0
        self._lock = threading.Lock()
        self._pending = {}
        self._closed = False
        self._on_event = on_event
        self._reader = threading.Thread(target=self._read_loop, name="cdp-live-reader", daemon=True)
        self._reader.start()

    def _read_loop(self):
        from websockets.exceptions import ConnectionClosed
        try:
            while True:
                raw = self.ws.recv()
                msg = json.loads(raw)
                mid = msg.get("id")
                if mid is not None:
                    q = self._pending.pop(mid, None)
                    if q:
                        q.put(msg)
                    continue
                method = msg.get("method")
                if method:
                    try:
                        self._on_event(method, msg.get("params") or {})
                    except Exception as e:
                        logger.info(f"live event 处理失败: {e}")
        except ConnectionClosed:
            pass
        except Exception as e:
            logger.info(f"live reader 退出: {e}")
        finally:
            self._closed = True
            for q in list(self._pending.values()):
                q.put({"error": {"message": "浏览器连接已断开"}})
            self._pending.clear()

    def send(self, method, params=None, timeout=15):
        if self._closed:
            raise RuntimeError("浏览器实时连接已断开")
        q = queue.Queue(maxsize=1)
        with self._lock:
            self._id += 1
            mid = self._id
            self._pending[mid] = q
            try:
                self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            except Exception:
                self._pending.pop(mid, None)
                raise
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            self._pending.pop(mid, None)
            raise RuntimeError("浏览器实时调用超时")
        if "error" in msg:
            raise RuntimeError(msg["error"].get("message") or "CDP 调用失败")
        return msg.get("result") or {}

    def raw_send(self, payload):
        with self._lock:
            try:
                self.ws.send(json.dumps(payload))
            except Exception:
                pass

    def close(self):
        self._closed = True
        try:
            self.ws.close()
        except Exception:
            pass


class LiveBrowser:
    def __init__(self, page, download_dir=""):
        self.page = page
        self.download_dir = download_dir or ""
        self.downloads = {}
        self.frames = queue.Queue(maxsize=2)
        self.events = queue.Queue(maxsize=16)
        self.stream = CDPStream(page.ws_url, self._on_event)
        self.stream.send("Page.enable")
        try:
            self.stream.send("DOM.enable")
        except Exception:
            pass
        self.stream.send("Emulation.setDeviceMetricsOverride", {
            "width": _VIEW_W, "height": _VIEW_H, "deviceScaleFactor": 1, "mobile": False,
        })
        if self.download_dir:
            try:
                import os
                os.makedirs(self.download_dir, exist_ok=True)
                self.stream.send("Page.setDownloadBehavior", {
                    "behavior": "allow", "downloadPath": self.download_dir,
                })
            except Exception as e:
                logger.info(f"下载目录设置失败: {e}")
        try:
            self.stream.send("Target.setDiscoverTargets", {"discover": True})
        except Exception:
            pass
        self.stream.send("Page.startScreencast", {
            "format": "jpeg", "quality": 62, "maxWidth": 1280, "maxHeight": 800,
            "everyNthFrame": 1,
        })

    def _emit(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            pass

    def _on_event(self, method, params):
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId") and frame.get("url"):
                self._emit({"type": "url", "url": str(frame["url"])})
            return
        if method == "Page.downloadWillBegin":
            filename = str(params.get("suggestedFilename") or "download")
            guid = str(params.get("guid") or "")
            if guid:
                self.downloads[guid] = filename
            self._emit({"type": "download", "state": "started", "filename": filename})
            return
        if method == "Page.downloadProgress":
            guid = str(params.get("guid") or "")
            state = str(params.get("state") or "")
            if state in ("completed", "canceled"):
                filename = self.downloads.pop(guid, "") or "download"
                self._emit({"type": "download", "state": state, "filename": filename})
            return
        if method == "Target.targetCreated":
            info = params.get("targetInfo") or {}
            tid = str(info.get("targetId") or "")
            url = str(info.get("url") or "")
            if (info.get("type") == "page" and tid and tid != self.page.target_id
                    and url.startswith(("http://", "https://"))):
                # 新标签页：关闭新 target，把当前面板导航过去，保持单画布交互。
                try:
                    from server.browser_manager import _http_json
                    _http_json(f"/json/close/{tid}", method="PUT", user_key=self.page.user_key)
                except Exception:
                    pass
                try:
                    self.handle({"type": "navigate", "url": url})
                    self._emit({"type": "url", "url": url})
                except Exception as e:
                    logger.info(f"新标签导航失败: {e}")
            return
        if method != "Page.screencastFrame":
            return
        data = params.get("data") or ""
        session_id = params.get("sessionId")
        if data:
            try:
                self.frames.put_nowait(data)
            except queue.Full:
                try:
                    self.frames.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.frames.put_nowait(data)
                except queue.Full:
                    pass
        if session_id is not None:
            self.stream.raw_send({"id": 0, "method": "Page.screencastFrameAck",
                                  "params": {"sessionId": session_id}})

    def next_frame(self, timeout=1.0):
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            return None

    def next_event(self, timeout=0.0):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def _mouse(self, event, x, y, button="left", click_count=1, buttons=0):
        typ = {"click": "mousePressed", "down": "mousePressed", "up": "mouseReleased",
               "move": "mouseMoved"}.get(event)
        if not typ:
            return
        if event == "click":
            self.stream.send("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": x, "y": y, "button": button,
                "clickCount": click_count, "buttons": 1,
            })
            self.stream.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x, "y": y, "button": button,
                "clickCount": click_count, "buttons": 0,
            })
            return
        self.stream.send("Input.dispatchMouseEvent", {
            "type": typ, "x": x, "y": y, "button": button,
            "clickCount": click_count, "buttons": buttons,
        })

    def _key(self, action, key, code, vk, text=""):
        typ = "keyDown" if action == "down" else "keyUp"
        params = {
            "type": typ, "key": key, "code": code,
            "windowsVirtualKeyCode": int(vk or 0), "nativeVirtualKeyCode": int(vk or 0),
        }
        if text:
            params["text"] = text
        self.stream.send("Input.dispatchKeyEvent", params)

    def handle(self, msg):
        typ = msg.get("type")
        if typ == "mouse":
            self._mouse(str(msg.get("event") or "click"), float(msg.get("x") or 0),
                        float(msg.get("y") or 0), str(msg.get("button") or "left"),
                        int(msg.get("clickCount") or 1), int(msg.get("buttons") or 0))
        elif typ == "wheel":
            self.stream.send("Input.synthesizeScrollGesture", {
                "x": float(msg.get("x") or 0), "y": float(msg.get("y") or 0),
                "xDistance": float(msg.get("deltaX") or 0),
                "yDistance": -float(msg.get("deltaY") or 0),
                "gestureSourceType": "mouse", "speed": 800,
            })
        elif typ == "key":
            self._key(str(msg.get("action") or "down"), str(msg.get("key") or ""),
                      str(msg.get("code") or ""), msg.get("vk") or 0, str(msg.get("text") or ""))
        elif typ == "text":
            text = str(msg.get("text") or "")
            if text:
                self.stream.send("Input.insertText", {"text": text})
        elif typ == "navigate":
            from server.browser_manager import _validate_url
            url = _validate_url(str(msg.get("url") or ""))
            self.stream.send("Page.navigate", {"url": url})
        elif typ == "reload":
            self.stream.send("Page.reload", {"ignoreCache": True})
        elif typ == "back":
            self._history(-1)
        elif typ == "forward":
            self._history(1)
        elif typ == "upload":
            self.set_file_input(str(msg.get("path") or ""))
        elif typ == "copy":
            text = self.page_text()[:20000]
            if text:
                self._emit({"type": "clipboard", "text": text})
            else:
                self._emit({"type": "error", "message": "页面没有可复制的文本"})

    def page_text(self) -> str:
        """返回页面可见文本，供宿主剪贴板使用（不做 HTML 解析）。"""
        r = self.stream.send("Runtime.evaluate", {
            "expression": "(document.body && document.body.innerText) || ''",
            "returnByValue": True,
        })
        return str((r.get("result") or {}).get("value") or "")

    def set_file_input(self, path: str):
        """把服务端已上传的文件塞进页面第一个 input[type=file]。"""
        if not path or not os.path.isfile(path):
            raise ValueError("上传文件不存在")
        doc = self.stream.send("DOM.getDocument", {"depth": -1})
        root = (doc.get("root") or {}).get("nodeId")
        if not root:
            raise ValueError("页面 DOM 未就绪")
        node = self.stream.send("DOM.querySelector", {
            "nodeId": root, "selector": "input[type=file]",
        })
        node_id = node.get("nodeId")
        if not node_id:
            raise ValueError("页面没有文件上传框")
        self.stream.send("DOM.setFileInputFiles", {
            "nodeId": node_id, "files": [os.path.abspath(path)],
        })

    def _history(self, delta):
        hist = self.stream.send("Page.getNavigationHistory")
        entries = hist.get("entries") or []
        idx = int(hist.get("currentIndex") or 0) + delta
        if 0 <= idx < len(entries):
            self.stream.send("Page.navigateToHistoryEntry", {"entryId": entries[idx]["id"]})

    def close(self):
        try:
            self.stream.send("Page.stopScreencast", timeout=3)
        except Exception:
            pass
        self.stream.close()
