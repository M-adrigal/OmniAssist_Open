# open-bot-avatar（vendored，不通过 npm 安装）

- 上游：https://github.com/DominikScholz/open-bot-avatar
- 版本：`open-bot-avatar@0.5.2`（0.4.0 没有原生 glass 材质，玻璃只能靠 CSS 滤镜凑，与官方演示差很远）
- 许可：MIT（见同目录 `LICENSE`）
- 用途：欢迎页那个会看向指针的几何头像

## 为什么是打包产物而不是依赖

本项目前端不引构建工具、不引 npm 依赖（`AGENTS.md` 4.1），所以上游的 ESM 包在这里用不了。
`open-bot-avatar.min.js` 是用 esbuild 打成的 IIFE，全局名 `OpenBotAvatar`，自包含、零运行时依赖。

## 重建

```sh
npm pack open-bot-avatar@0.5.2 && tar -xzf open-bot-avatar-0.5.2.tgz
cat > entry.js <<'EOF'
export * from './package/dist/index.js';
export * from './package/dist/dom/index.js';
export { glass } from './package/dist/dom/materials/glass.js';
export { fluffy } from './package/dist/dom/materials/fluffy.js';
EOF
npx esbuild@0.25.0 entry.js --bundle --format=iife --global-name=OpenBotAvatar \
  --minify --target=es2020 --outfile=open-bot-avatar.min.js
```

## 用到的 API

- `OpenBotAvatar.getExample('chat')` → 头像定义（一条 SVG 轮廓 + 眼睛位置）
- `OpenBotAvatar.mountAvatar(el, { definition, color, followPointer, state, mood })`
- `material` 从 0.5 起传**值**不传名字：`OpenBotAvatar.glass` / `OpenBotAvatar.fluffy`；传字符串 `'glass'` 会静默画成平涂并只 `console.warn` 一次
- `avatar.update({ ... })` / `avatar.destroy()`
- 状态值：`idle` / `thinking` / `working` / `waiting` / `blocked` / `done`

调用点在 `static/js/11c-bot-avatar.js`。
