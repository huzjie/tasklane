## 这个 PR 做了什么

<!-- 一句话概括。 -->

## 关联 Issue

<!-- Closes #123 / Refs #456 -->

## 变更类型

- [ ] feat（新功能）
- [ ] fix（缺陷修复）
- [ ] docs（文档）
- [ ] refactor / perf（重构 / 性能）
- [ ] test（测试）
- [ ] build / ci（构建 / 流水线）
- [ ] BREAKING CHANGE（破坏性变更，需配 ADR）

## 自检清单

- [ ] 没有引入任何第三方依赖（纯标准库）
- [ ] 代码兼容 Python 3.8 语法（没有 `list[int]` 运行期注解、`match`、`X | Y` 等）
- [ ] 路径一律用 `os.path.join`，没手写 `\` 或 `/`
- [ ] 新增/变更行为有对应 `unittest` 用例，`make test` 全绿
- [ ] `make lint` 通过
- [ ] 动了公共 API 签名？若是，已附 ADR 并更新 `docs/compat.md`
- [ ] 影响架构的决策已补 ADR（`adr/NNNN-*.md`）
- [ ] 提交信息符合 Conventional Commits

## 影响与风险

<!-- 这个改动可能影响谁？有没有迁移/兼容性风险？如何回滚？ -->

## 备注

<!-- 给评审者的额外上下文、截图、benchmark 对比等。 -->
