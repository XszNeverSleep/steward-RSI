# data/

- `mock/<domain>/`：领域工具读取的合成数据。`media/` 下放合成的小票、账单 PDF、餐食图片等。
- `mock/profiles/`：只读的用户 Profile（mock JSON），通过 `context_ref` 引用。

**受保护**：优化器不得修改。数据版本记录在 `RunManifest.mock_data_version`。只允许合成数据，禁止真实个人数据。
