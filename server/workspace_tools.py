"""给 Agent 的工作区文件清单。"""
import os

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def list_workspace_files_tool(_public_id=None, _session_id=None):
    if not _public_id or not _session_id:
        return {"error": "缺少用户或会话身份"}
    from agent.session_files import workspace_dir, scoped_state
    ws = workspace_dir(_PROJECT_ROOT, str(_public_id), str(_session_id))
    if not os.path.isdir(ws):
        return {"error": "工作区不存在"}
    # scoped_state 的 root 是用户根（document_output/{public_id}），不是工作区目录。
    user_root = os.path.dirname(os.path.dirname(ws))
    state = scoped_state(user_root, _session_id)
    # scoped_state 的键相对用户根（含 workspaces/{sid}/ 前缀）；
    # 工具输出改成「工作区相对路径」（apps/...、uploads/...），
    # 与终端 cwd、上传清单里的相对路径保持一致，模型不用再自己剥前缀。
    prefix = f"workspaces/{_session_id}/"
    files = []
    for rel in sorted(state):
        if "/vendor/" in f"/{rel}" or rel.endswith("/deps.json"):
            continue
        path = rel[len(prefix):] if rel.startswith(prefix) else rel
        files.append({"path": path, "size": state[rel][1]})
    return {"files": files, "count": len(files)}
