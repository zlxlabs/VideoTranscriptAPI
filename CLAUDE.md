risk-tier: personal

# 代码设计上的要求
- 所有测试脚本的 console 日志输出禁止出现 emoji 和中文，请使用纯英文。
- 如果是 python 项目，记得配置虚拟环境并在虚拟环境中运行代码。
- 尽量保证编程语言的唯一性，避免多种编程语言混杂,比如 C++ 和 python 混杂。
- 设计项目时需要考虑全平台的兼容性，注意文件路径和文本编码。

# 工作流程  
- `make lint`（ruff F821），CI quality-main 调用。
