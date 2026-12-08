# 邻里工具借还站

社区共享工具借用登记系统，使用 FastAPI、SQLite、Jinja2 和 Bootstrap。

## 功能

- 管理物品名称、总数量、押金、审核规则与启停状态
- 居民登记姓名、电话、借用数量和预计归还时间
- 待审核申请先占用库存；审核通过后转入已借出，驳回后释放占用
- 归还后库存实时恢复，超过预计归还时间自动显示为逾期标红
- 并发提交使用 SQLite `BEGIN IMMEDIATE` 事务串行校验，防止超借
- 借用列表支持分页、姓名/电话/物品搜索和状态筛选
- 停用物品保留全部历史记录与物品、押金快照
- CSV 使用 UTF-8 BOM 导出，兼容 Excel 中文显示
- 所有时间以 UTC 存储，页面按北京时间（Asia/Shanghai）显示

## 启动

```powershell
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

首次启动会创建 `community_tools.db`，并预置电钻、折叠梯和投影仪示例物品。

访问：

- 居民端：`http://127.0.0.1:8000/`
- 物品管理：`http://127.0.0.1:8000/admin/items`
- 借用管理：`http://127.0.0.1:8000/admin/loans`
- CSV 导出：`http://127.0.0.1:8000/admin/loans/export.csv`

可通过环境变量 `DATABASE_PATH` 指定数据库文件位置。

## 测试

```powershell
python -m pytest
```

测试覆盖超借与并发竞争、数量为 0、归还时间早于当前借出时间、跨零点逾期判断、停用保留历史、分页筛选与 CSV 中文编码。

## 库存口径

`可借数量 = 总数量 - 待审核数量 - 已借出未归还数量`。

待审核记录处于预留状态，不计入首页“在借数量”，但会占用库存。免审核物品提交后直接转为已借出。

