# dhcpv6-prefix-delegation-validator

验证 DHCPv6 PD、DUID 和中继租约的**离线**状态机与分析器。

> 本项目不发送、不构造任何真实 DHCPv6 报文，也不绑定任何 socket。
> 它只消费已记录/模拟的消息事件（Solicit/Advertise/Request/Renew/
> Rebind/Reply/Release 与路由通告），按时间片推演前缀归属并输出分析报告。

## 功能

- PD 状态机：`offered → bound → rebinding → expired → reclaimed`（含 `released`）
- 持久化租约库：`LeaseStore` 以 JSON 原子写盘，重启后租约状态可恢复
- 前缀池：按需拆分更大的空闲块（如 /48 → /56），回收后自动合并兄弟块
- DUID 变更：续租前更换 DUID 时，新 DUID 得到 `NoBinding`，旧 IA_PD
  租约继续持有前缀直到 valid lifetime 到期
- 租约回收：valid lifetime 到期后再过 `reclaim_grace` 个时间片才允许复用，
  覆盖晚到的 Rebind/Reply
- 旧 Reply 晚到：已回收/已过期的租约或更旧 xid 的 Reply 一律忽略
- 每个时间片计算前缀归属；冲突前缀（双属主）以 DUID 列表表示

## 输出

`PDEngine.run(events, horizon)` 返回报告：

- `ownership`：每个时间片 `prefix -> duid`（冲突时为排序后的 DUID 列表）
- `conflicts`：冲突前缀，类型含 `lease-overlap`（双租约）、
  `route-mismatch`（回程路由与租约链路不一致）、`route-overlap`（双中继同前缀）
- `unallocatable`：不可分配范围（`pool-exhausted` / `fragmented`）
- `reclaim_points`：安全回收点（`valid_until + reclaim_grace`），
  含已实际回收与对存活租约的预测

## 运行测试

```sh
python -m unittest discover -s tests -v
```

兼容 Python 3.8.2（语法经 `ast.parse(feature_version=(3, 8))` 校验），
仅依赖标准库。测试覆盖续租、重绑定、前缀回收与复用、双中继路由冲突、
DUID 变更未释放、晚到 Reply、前缀拆分/合并与租约持久化。

## 最小示例

```python
from dhcpv6pd import Event, MsgType, PDEngine

engine = PDEngine(["2001:db8::/48"], reclaim_grace=5)
events = [
    Event(0, MsgType.SOLICIT, duid="cpe-1", iaid=1,
          preferred_lifetime=30, valid_lifetime=60,
          relay_link="relay-A/eth0", xid=1),
    Event(0, MsgType.REQUEST, duid="cpe-1", iaid=1,
          preferred_lifetime=30, valid_lifetime=60,
          relay_link="relay-A/eth0", xid=1),
    Event(30, MsgType.RENEW, duid="cpe-1", iaid=1,
          preferred_lifetime=30, valid_lifetime=60, xid=2),
]
report = engine.run(events, horizon=100)
print(report["ownership"], report["conflicts"], report["reclaim_points"])
```
