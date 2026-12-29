# 星驰 HTTP 出站约定

`core/client.py` 使用项目共享的 TLS 配置校验证书链和主机名。每个响应独占一条连接，取消流时网关可以中断该连接。客户端只使用调用方显式指定的代理，不继承系统代理，不跟随重定向，也不在传输层重发请求。

## 请求和响应

| 入口 | 请求体 | Accept | Accept-Encoding | 成功响应 |
|---|---|---|---|---|
| `open_stream` | UTF-8 JSON | `text/event-stream` | `identity` | SSE 或兼容的 JSON 回退 |
| `post_json` | UTF-8 JSON | `application/json` | `gzip` | 未压缩或单层 gzip JSON |
| `_get_json` | 无 | `application/json` | `gzip` | 未压缩或单层 gzip JSON |

POST 使用紧凑 JSON，`Content-Type` 为 `application/json`。GET 不发送请求体或对应的内容类型。客户端按大小写无关的媒体类型判断，忽略类型参数，并接受 `application/*+json`。缺少 `Content-Type` 时保留原有正文解析路径。有冲突的重复类型、未知编码或无法解析的 JSON 会产生 502。

流式请求由 Python HTTP 栈发送 `Accept-Encoding: identity`。传输层不预读正文。调用方用 `read1()` 读取已到达的数据，结束或取消时须关闭响应。分块传输由标准库处理。上游若强制压缩成功的流式响应，客户端会立即关闭并返回 502。部署时应让反向代理保留 SSE 的原始字节并及时发送。

成功流的响应头只保留规范化的 `Content-Type` 和有效的 `Retry-After`，不转发 Cookie、服务器标识、跟踪字段或逐跳头。非流式 JSON 接口只返回解析结果。网关应按下游实际响应重新生成响应头。

网关生成的 SSE 发送 `Cache-Control: no-store, no-transform` 和 `X-Accel-Buffering: no`，提示中间代理不要缓存、变换或延迟发送事件。非流式推理响应也禁止缓存。代理仍需允许上游控制缓冲。该改动保留原有的网关诊断头，公开部署应按访问范围过滤账号和模型等诊断字段。

## 超时和错误

- `ADMIN_UPSTREAM_CONNECT_TIMEOUT` 默认 10 秒，限制 HTTPS 建连阶段。更短的调用方超时仍然有效。设为 0 则沿用调用方超时。建连后恢复调用方的读写超时。流式读取使用 `XINGCHI_STREAM_IDLE_SECONDS`，默认 180 秒，约束单次等待时间。
- 非流式 JSON 正文最多 16 MiB，错误正文最多 64 KiB。两个上限都分别用于接收和解压后的正文。长度未知时最多多读一个字节判断是否超限。gzip 必须是完整单成员数据，拒绝截断、尾随数据或多层编码。JSON 读取超时映射为 504，正文损坏或读取中断映射为 502。
- HTTP 错误保留原状态码。`Retry-After` 接受十进制秒数或 HTTP 日期，日期统一转为 GMT。重复、过长或不可解析的值会被忽略。无法完整读取或解压时，`UpstreamError.body` 为空并设置 `body_incomplete=True`。调用方应排除此类错误的自动重试。原始错误正文仅供内部分类，异常字符串只含状态码。
- 跳转响应不会读取正文或使用 `Location` 发起新请求。错误响应由客户端关闭。

## 离线验证

安装项目依赖及 pytest 后，从仓库根目录运行 `python -m pytest -q tests/test_xingchi_transport.py`。测试仅使用合成数据和回环服务。临时证书仅用于验证本地 HTTPS，不修改系统信任库。
