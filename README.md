# Anima Studio · 移动端优先 ComfyUI 多工作流创作台

一套基于 **FastAPI + 原生轻量前端** 打造的 ComfyUI 移动端/桌面端全栈创作台（针对 **16GB 显存** 深度优化），将 **MJ 4.5 双采写实摄影、Qwen2.1 9步全功能编辑、16:9 角色设定三视图、MOSS 收官流、Krea2 动漫、H3 视频导演、漫转真** 统一整合在一个免切换、手机端丝滑的 Web App 里。

---

## 核心功能亮点

- **🎨 MJ 4.5 双采摄影（`/mj`）**：MOSS 一采 + Krea2 二采高清接力；支持 **6 套「一采 × 二采」王炸组合一键切换**、按底模自动匹配最优步数 / CFG / 二采 `start_at_step`、自带 Turbo 免叠 DMD 保护、可视化带图底模 & 二采 LoRA 多选叠加（`-1.00 ~ 2.00` 独立强度滑块）、内置写实人像摄影云端提示词引擎。
- **⚡ Qwen2.1 9步全功能工作台（`/qwen21`）**：单图/多图编辑、智能扩图、万物移除、独立遮罩局部重绘、9步极速生图；内置 **6 大一键联动场景**（单图角色图 / 角色+服装出设定图 / 任意图换脸 / 任意图换装 / 换脸+换衣 / 三图捏人），自动联动换头/一致性 LoRA 与比例；可选无缝对接 `ai-pose-gallery-zh` 角色脸库 / 服装库 / 姿势库与三级分类筛选。
- **🧩 角色设定三视图（`/charsheet`）**：原画风 1:1 保留，16:9 无缝左大特写（真实五官）+ 右正/左45°/背三视图（小脸涂灰防污染），支持 H3 Image / Qwen 四路 / Qwen2.1 9步三套方案。
- **🌿 MOSS 收官流（`/moss-final`）**：25 步写实文生图 / 动漫转真人 / 多风格底模可视化带图选卡（自动 360×480 JPEG 压缩缓存，手机端秒开）。
- **🎬 H3 视频导演（`/h3`）**：支持虚空折叠 8+8 / 天阶仿生 15 步 / 无损融合 10 步多路线，支持云端 Gemini 或本地 GGUF VL 模型生成分镜与对白提示词。
- **🖼️ 全站统一画廊与手机端体验（`/gallery`）**：支持双指捏合缩放、双击放大、下拉关闭、左右切图、手机侧滑返回键拦截、跨页面一键接力（出图 → 角色图 / 漫转真 / Qwen2.1 / H3 视频）。

---

## 3 步快速启动

### 1. 安装依赖（Python 3.10+）
```bash
pip install -r requirements.txt
```

### 2. 配置你的本机路径
复制模板并编辑 `config.json`：
```bash
cp config.example.json config.json
```
只需修改关键 3 项：
- `comfy`：你的 ComfyUI 地址（默认 `http://127.0.0.1:8188`）
- `comfyui_dir`：你的 ComfyUI 根目录路径（例如 `D:/ComfyUI`）
- `output_dir`：你的 ComfyUI `output` 目录路径（例如 `D:/ComfyUI/output`）
- （可选）`gemini.api_key`：填入 Gemini API Key 并设 `gemini.enabled: true`，即可启用云端写实人像提示词扩写、润色与识图反推；不填也可正常离线生图。
- （可选）`require_token: true` + 自定义 `token`：外网/局域网访问鉴权密码。

### 3. 启动服务
- **Windows**：双击 `start.bat`（或命令行运行 `python server.py`）
- **Linux / macOS**：`chmod +x start.sh && ./start.sh`

浏览器打开 `http://127.0.0.1:8765` 即可使用（局域网手机直接访问 `http://<电脑局域网IP>:8765`）。

---

## 模块按需适配说明

本应用通过 ComfyUI 的 `/object_info` 动态探测你本机已安装的底模与 LoRA，**无需装齐所有模型即可按需使用任意单个模块**：

| 模块 | 依赖的核心模型 / 插件（按需安装） |
|---|---|
| **MJ 4.5** | MOSS 系列 UNet + Krea2 系列 UNet/Checkpoint（可选 `ComfyUI-Spectrum-MOSS`、`TE_MAN`） |
| **Qwen2.1 9步** | `qwen_image_2.1_turbo` + `qwen3vl_8b` CLIP + Qwen2.1 功能 LoRA（可选 `ai-pose-gallery-zh` 启用角色/服装/姿势库） |
| **角色设定图** | H3 Image / Qwen-Image-Edit / Qwen2.1 任选其一即可 |
| **Krea2 动漫 / 漫转真** | Krea2 Turbo 底模 + 对应动漫/写实 LoRA |
| **Anima 抽卡 / 照图** | Anima 系列底模 |
| **H3 视频** | MiniMax H3 视频底模与工作流节点 |

---

## 安全与开源提示
- `config.json`、`data/` 及所有图片缓存均已写入 `.gitignore`，请勿将含个人 API Key 的 `config.json` 提交至公开仓库。
- 本项目仅供个人学习与创作研究使用，请遵守当地法律法规与各开源模型许可证。
