## Task Monitor · DSH 派单 2.0

- 沿用当前用户的模型与推理偏好。旧 Flash/Pro 提示只在用户选择相应自动路由时适用，不主动换模型、升级推理、切换付费来源或增加探测请求。
- 先判断完整交付所省工作能否覆盖交接、验收和返工。可确定性批处理优先本地程序。一次交接目标、约束、允许修改、输入与输出、必要自检和逐项验收。DSH 执行时 Codex 可以并行做不冲突的工作，保留单任务约束。
- 原生 dsh_submit 与 Task Monitor 的 dsh_agent 只选一个入口。先查 dsh_status。2.0 支持 tool_profile（coding、inspect、research、office、general、full）和 extra_tools。inspect 仅用于适合其工具集的只读审查，工具筛选不是隔离沙箱。提供 evidence_files，每行一个项目相对路径，包括主要输入、代码、测试、依赖清单和预期输出。禁止传密钥、私密日志或未经授权的资料。缺少能力先评估，按原授权在同一任务追加明确工具，必要时显式 full。
- 进度优先 dsh_read(view=brief)。需要变化时 view=changes 加 after_seq 和 wait_ms（最多 12000），无变化不重复读取。可做独立工作时先推进。gap 或 reset 时按 through_seq 和 next_before_seq 回读完整页。结束用 view=receipt 读交付和检查点，必要时回读 full。老版本保留原接口。Task Monitor 绑定入口可用 dsh_result 查看对应视图。
- 中断先核实 running、queued_messages、background_jobs 和外部进程。比对实际文件与测试，保存已完成项，原范围用原 task_id 和新 request_id 补差，发送不明复查原编号。两次相同失败、需要改方案或缺关键证据时 Codex 接管。新范围创建新任务，勿把旧授权带入新范围。
- Codex 逐条核对验收条件、实际差异和关键测试。输入、依赖、环境和标准未变时复用可靠证据。待验收、已读和已取消均不算通过。2.0 任务在独立核实后用 dsh_review(task_id,through_seq,decision,evidence,revision) 登记 accepted、rework 或 takeover。通过时带最新 view=receipt 的 revision、游标和简短脱敏证据。手工补核 missing、unreadable 和终端写入。记录过期要重新核对，不能把 DSH 自报当成验收。
