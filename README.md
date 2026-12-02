# ComfyUI-Updream

把 [Updream](https://www.updream.cn)（B 站 AI 创作平台）接入 ComfyUI：

1. **接管官方 API 节点**：Updream 支持的官方 API 节点（Seedance / Seedream / MiniMax H3 / Kling / Vidu）执行时改走 Updream 通道，**扣 Updream 积分**而不是 Comfy 官方积分。节点 ID、输入输出完全不变，官方模板工作流打开即用。
2. **运行前精确预估**：节点右上角角标实时显示预计消耗（如 `~350 积分`），与官方价格牌同一机制。
3. **运行后实际消耗**：节点下方与控制台显示真实扣费（生成前后余额差值），并**自动校准**单价表——下次预估更准。
4. **自有节点**：Updream 全模型（图片/视频/LLM/语音/音乐）+ 积分查询节点。

> 通过官方 [Updream CLI](https://www.bilibili.com/aka/cli/) 调用，首次使用自动下载（Windows / macOS，含 SHA256 校验），无需手动安装。

## 安装

1. 把本仓库克隆/解压到 `ComfyUI/custom_nodes/ComfyUI-Updream`
2. 复制 `config.example.json` 为 `config.json`，填入 API 密钥（[updream.cn](https://www.updream.cn) → 设置 → API 密钥，`sk-` 开头）
3. 重启 ComfyUI

也可以用环境变量 `UPDREAM_API_KEY` 代替配置文件。首次生成时若 `bin/` 下没有 CLI 会自动下载。

## 接管的官方节点（13 个）

| 官方节点 | Updream 模型 |
|---|---|
| ByteDance Seedance 2.0 Text to Video | `sed2` / `sed2-fast` / `sed2-mini` |
| ByteDance Seedance 2.0 First-Last-Frame to Video | 同上（首帧 `image` / 尾帧 `last_image`） |
| ByteDance Seedance 2.0 Reference to Video | 同上（参考图 `ref_images` / 参考视频 `ref_videos`） |
| ByteDance Seedream Image (V2) | `seedream 5.0 pro`→`seedream-5.0-pro`、`seedream 5.0 lite`→`seedream-5.0-flash` |
| MiniMax H3 Text/FirstLastFrame/Reference to Video | `hailuo-h3` |
| Kling Text to Video / Image to Video（v2-5-turbo 档） | `kling-v2-5-turbo` |
| Vidu Q2 Image/StartEnd to Video（viduq2-pro 档） | `vidu-q2-pro` |

- 节点右上角显示预估角标；生成后节点下方显示实际消耗与余额。
- 官方节点中 Updream 没有的模型选项（如 Seedream 4.x、viduq2-turbo）会给出明确报错，不会静默扣费。
- 不支持的能力（参考音频、ByteDance 资产库引用）会明确报错。
- 在 `config.json` 设 `"override_builtin": false` 可完全关闭接管，恢复官方行为。

## 积分预估与自动校准

Updream 服务端不下发单价，`credit_rates.json` 内置经验费率（`estimated`，角标带 `~` 前缀）。
每次生成后插件用余额差值计算真实单价，写入 `credit_rates_calibrated.json`（`calibrated`，角标不再带 `~`），刷新页面后角标即为实测精准预估。

```
⚡ ~350 积分     预估（经验费率）
⚡ 60 积分       实测校准后的精准值
⚡ 积分待首次实测  无费率数据，生成一次后自动获得
```

安全护栏：`config.json` 里 `max_credits_guard`（默认 0=关闭）——预估消耗超过该值时在提交前直接阻断，防止误操作高额扣费。

## 自有节点（分类：Updream）

| 节点 | 说明 |
|---|---|
| Updream 积分查询 | 余额、今日/本月已用、会员信息、会话累计消耗 |
| Updream 图片生成 | 全部图片模型（绘梦/画境/Seedream/Qwen Image/Flux/MJ…），支持参考图 |
| Updream 视频生成 | 全部视频模型（Kling/Seedance/Wan/Hailuo/VIDU…），支持首帧图 |
| Updream 文本生成 (LLM) | DeepSeek / Gemini / Qwen / Kimi 等 |
| Updream 语音/音乐生成 | 文件保存到 `output/updream/` |

## 配置（config.json）

```json
{
  "api_key": "sk-xxxx",
  "project_id": "",
  "override_builtin": true,
  "max_credits_guard": 0
}
```

- `project_id`：留空自动创建专用项目「ComfyUI 生成」，生成内容同步出现在 Updream 网页端。
- `override_builtin`：是否接管官方节点。
- `max_credits_guard`：单次预估消耗上限（积分），0 = 不限制。

## 兼容性

- 需要支持 V3 节点与 VIDEO 类型的 ComfyUI（2025 下半年之后的版本均可）。
- 接管层对每个官方节点做了独立 try/except：ComfyUI 版本里没有某个节点时自动跳过，不影响其余功能。
- 支持 Windows 与 macOS（Updream CLI 官方仅提供这两个平台；Linux 可自行编译 CLI 放入 `bin/`）。
- 生成会真实消耗 Updream 积分，请先用低价模型（如 `cheap-b-2` 约 5 积分/张）验证流程。

## 文件结构

```
updream_core.py      CLI 调用、鉴权、项目、生成、素材上传、积分差值统计
credit_estimator.py  费率查询、预估、实测自动校准、角标 JSONata 生成
credit_rates.json    内置经验费率表（estimated/verified）
cli_download.py      CLI 自动下载（按平台 + SHA256 校验）
nodes_v3.py          自有 V3 节点
overrides.py         官方节点接管层（通用适配器 + 映射表）
```

## License

MIT
