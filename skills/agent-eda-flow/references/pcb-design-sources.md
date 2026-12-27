# PCB 布局布线与签核来源指南

核查日期 2026-12-08（2026-12-27 自主画板对齐）。用于 AgentEDA-Flow 的自主板级约束配置、显式绘改决策与 `signoff` 评审（历史 `auto-layout` 策略仅作兼容参考，禁止代画）。自主绘改入口见 [自主绘改指南](../../../docs/AGENT_DRAWING.md)，历史工艺对照见 [Agent PCB 设计与复核流程](pcb-design-workflow.md)。

## Agent 怎样使用

1. 先确认板层和叠构、制造商与订单工艺、器件完整型号和封装，以及这次要检查的网络或区域。把实际适用的条件随结论记录。
2. 制造能力查选定服务的工艺表和订单条件。器件布局查对应型号的数据手册、参考设计和评估板。EDA 对象、规则优先级和 API 查正在使用的编辑器及版本。通用应用笔记帮助解释机理，论坛案例帮助提出待验证的问题。
3. 给每项结论记录来源机构或作者、文档名、版本或章节、原文链接、核查日期、适用条件及证据。资料相互冲突时，先核对对象、单位、工艺和版本，再选择匹配这一板的条目。仍有差异时，在结果中保留各自出处和待确认项。
4. 输出时区分可自动检查的约束、布局建议与待复核事项。对自动检查给出板上对象或位置、实测值及判据。用通过、临界、失败的样例验证规则。按照来源许可选择可发布的内容，本仓用自写说明、原文链接与自建样例记录依据。

## 制造约束与 EDA 数据

| 设计问题 | 摘要与适用条件 | 来源 |
| --- | --- | --- |
| 嘉立创常规四层板线宽、间距、过孔 | 查 PCB 工艺能力部分，记录完成铜厚、孔型、最小线宽线距和孔径。分别保存加工下限、设计目标和成本提示。硬板、FPC、HDI 各有自己的数据，使用与订单匹配的行。旧工艺文章用于理解历史口径。 | [嘉立创工艺能力总览](https://www.jlc.com/portal/vtechnology.html) · [嘉立创制造工艺要求](https://www.jlc.com/portal/q7i35541.html) |
| 阻抗与叠层 | 用订单叠构编号定位介质厚度和介电常数，并区分走线层、参考层及传输线结构。专业版图层管理器页面说明了编辑器记录的物理堆叠与下单选择之间的关系。 | [嘉立创 PCB 多层板层压结构查询](https://m.jlc.com/portal/server_guide_36372.html) · [嘉立创 EDA 图层管理器](https://prodocs.lceda.cn/cn/pcb/tools-layer-manager/index.html) |
| 线宽、间距、过孔和局部例外 | 专业版设计规则页分别说明线宽上下限、过孔、网络间及区域规则。约束区域页给出区域、网络间与网络规则的优先级。用这些定义把规则绑定到具体网、网类或区域，并核对应用到编辑器后的结果。 | [专业版设计规则](https://prodocs.lceda.cn/cn/pcb/design-design-rule/) · [专业版约束区域](https://prodocs.lceda.cn/cn/pcb/place-constraint-region/) |
| 签核输入和原生 DRC | 用专业版文档确认 DRC 的检查范围和结果定位。CLI 指南可查 `PCB_Drc.check` 与 `PCB_ManufactureData.getGerberFile`。输出文件中 `.GTS` 和 `.GBS` 对应正反面阻焊开窗，可用于实测阻焊桥几何。板框和钻孔各有对应文件。 | [专业版检查 DRC](https://prodocs.lceda.cn/cn/pcb/design-check-drc/) · [专业版命令行客户端](https://prodocs.lceda.cn/cn/api/guide/cli.html) · [专业版导出 Gerber](https://prodocs.lceda.cn/cn/pcb/export-pcb-fabrication-file-gerber/index.html) |
| 跨 EDA 的规则表达 | 从 Altium 学习如何表达规则值、适用对象和优先级。其制造规则还明确了孔环、孔到孔间距、阻焊桥与丝印间距属于不同的检查。制造阈值取自实际板厂及订单条件。 | [Altium Designer · Routing the PCB](https://www.altium.com/documentation/altium-designer/pcb/routing) · [Altium Designer · Manufacturing Rule Types](https://www.altium.com/documentation/altium-designer/pcb/design-rule-types/manufacturing) |

## 布局与布线策略

| 设计问题 | 摘要与适用条件 | 来源 |
| --- | --- | --- |
| 整板功能分区与关键网顺序 | 从官方案例提炼结构件先定位、按原理图功能分组、按飞线调整摆位、关键网优先。课程示例中的数值保留为案例参数。 | [嘉立创教育 · 第 2 章 PCB 设计学习](https://wiki.lceda.cn/zh-hans/contest/e-contests/basic-training/pcb-design.html) |
| Buck 输入电容、开关节点和反馈 | 根据拓扑识别高频脉动电流回路，再核对输入旁路到 VIN/PGND 的实际连接与同层路径。将开关节点与敏感反馈的相对位置作为审查点。TI 和 ADI 的图适合解释策略，具体型号从数据手册与评估板提取器件位置和连接方式。 | [嘉立创教育 · 模块练习](https://wiki.lceda.cn/zh-hans/contest/lq-contests/module-exercises.html) · [TI SNVA721A · Buck Converter Layout Considerations](https://www.ti.com/lit/an/snva721a/snva721a.pdf) · [Analog Devices AN-136](https://www.analog.com/en/resources/app-notes/an-136.html) |
| 晶振、负载电容和参考地 | 从原厂手册核对晶振类型、引脚和推荐布局，再用板上叠层验证晶振周围的参考地和敏感走线。课程示例的板边距离、地孔间距与净空尺寸只在适用的设计条件下引用。 | [ST AN2867 · 振荡器设计指南](https://www.st.com/resource/en/application_note/cd00221665.pdf) · [嘉立创教育 · 模块练习](https://wiki.lceda.cn/zh-hans/contest/lq-contests/module-exercises.html) |
| 快沿信号回流、差分和跨分割 | 用 TI 的回流与环路面积章节解释风险，用 Altium 的 Return Path 和 Matched Lengths 条目理解检查对象。项目检查需要实际铜皮、分割与层转换数据，USB、以太网等具体指标查对应器件和接口。 | [TI SCAA082A · High-Speed Layout Guidelines](https://www.ti.com/lit/an/scaa082a/scaa082a.pdf) · [Altium Designer · High Speed Rule Types](https://www.altium.com/documentation/altium-designer/pcb/design-rule-types/high-speed) |

## 海外社区案例

- **AP63205 尖峰排查**。帖子有布局与测量描述，可作为审板样例。查看输入旁路电容是否贴近 VIN 和 GND，并检查地端返回路径。引用时注明帖子与回复号，把修改效果和原因保留为待验证。 [EEVblog · AP63205 讨论](https://www.eevblog.com/forum/projects/spikes-in-diodes-ap63205-switching-supply-design/)
- **STM32L433 四层板晶振地**。帖中有分层截图和不同意见，适合用来检验 Agent 是否会辨认局部地、主参考平面和过孔连接，再对照 AN2867 和具体封装。 [ST Community · 晶振局部地讨论](https://community.st.com/stm32-mcus-boards-and-hardware-tools-26/pcb-layout-for-oscillator-separated-gnd-plane-confusion-162241)

## 示范记录及首批实现顺序

- **阻焊桥**。分别记录板厂工艺页要求的度量和 Gerber 上实际测得的开窗间距。工艺表若以铜焊盘间距给制造能力，就按那个口径单独检查。仅有铜焊盘几何时，可以报告板上预检结果，实际阻焊桥标记为待复核。 [嘉立创工艺能力总览](https://www.jlc.com/portal/vtechnology.html) · [专业版导出 Gerber](https://prodocs.lceda.cn/cn/pcb/export-pcb-fabrication-file-gerber/index.html)
- **首批可执行约束**。采用工程选定的阈值与离线 DRC 检查线宽、铜间距、通孔孔径、孔边间距和孔环。孔边间距对同网也生效。板级约束同时驱动器件固定位置、关键焊盘邻近性、关键网优先次序及走层。三个可重跑的 [板级计划](../../../examples/board-plan/) 提供来源记录实例。
