# 新拓银项目查询权限 · 四表版合并说明

2026-12-22｜适用于已经合并 2026-12-17 版 project9 的后端

## 交付内容和发布范围

本次更新在 KLCLab2 的开发目录完成，未改动线上代码、进程、开关或业务库。交付包中的 `project9.patch` 是相对 12 月 17 日已合并版本的增量，保留了该版本的登录身份传递、日期处理和数值比较。不要将 12 月 16 日首版补丁叠加应用。开发版也已补齐上述功能。

合并后仍默认使用 `legacy`。独立测试进程启用 `XTY_SQL_PERMISSION_MODE=project9` 后，聊天 SQL 工具只允许下文的 9 个权限、11 个场景。其他业务查询不在本次范围内。开关对整个进程生效。

## 授权流程

依据《用户角色与权限关联_四表字段说明.md》，由服务端从登录态取得 `user_id` 和 `tenant_id`。其中 `user_id` 对应 `t_user.ID`。模型、问题文本、请求中自带的权限列表以及员工档案编号都不能提供或替代这个 ID。

| 步骤 | 关联 | 校验 |
| --- | --- | --- |
| 1 | `tb_user_enterprise_role_tenant ur` | 按 `ur.USER_ID = %s AND ur.TENANT_ID = %s` 绑定登录用户、当前租户 |
| 2 | `t_enterprise_role r` | `r.ID = ur.ENTERPRISE_ROLE_ID`，核验角色归属及角色状态 |
| 3 | `tb_enterprise_role_menu_tenant rm` | 同时关联 `rm.TENANT_ID = ur.TENANT_ID` 和 `rm.ENTERPRISE_ROLE_ID = ur.ENTERPRISE_ROLE_ID` |
| 4 | `t_enterprise_menu m` | `m.ID = rm.ENTERPRISE_MENU_ID`，核对权限点状态、ID 和 CODE |

完整参数化查询见包中的 `four-tables.sql`。它是查询模板，参数顺序为用户 ID、租户 ID。四表返回的是原始角色与菜单记录，有效权限还要经过 `resolve_grants` 校验。使用左连接保留没有菜单的角色，使多角色关联不会被连接条件悄悄忽略。两张关联表均未附加不存在的状态列。

**菜单权限和项目数据范围分别校验。** 四表查询不读取员工档案、企业套餐或菜单展示状态。读项目业务数据前，另行校验员工仍绑定当前登录用户、在职和锁定状态、租户有效性，再通过 `t_project_user` 计算项目范围。缺少有效员工绑定时仍拒绝访问项目数据。该检查防止员工换绑后旧会话继续查询项目。模型推理前、推理结束后各读取一遍授权和项目范围。查询时快照无法保证最终检查之后的并发撤权与执行完全同步。

## 相对旧版的授权变化

- 取消从员工档案反推用户 ID 的依赖。查菜单无需 `staff_id`，读取项目数据仍需要有效的员工身份。
- 取消套餐菜单交集、套餐期限及 `VIEW_STATUS` 过滤。只要四表中仍有有效授权，界面隐藏或套餐变化本身不会取消该授权。如果 SaaS 独立使用这些条件拦截数据，需先确认其生效规则再切换流量。
- 父子菜单不自动继承。持有 42 不能查询月度预算。仅持有 240 时可以查对应可见项目的预算，不能查询项目列表或展示项目名称、编号。子场景缺少 42 时，项目名称、编号仅可用作精确定位条件，不可作范围筛选、展示或排序。250 按其独立映射展示项目标签。
- 不再根据“超级管理员”名称或角色层级推定全项目权限。所有角色都须拥有目标菜单，且企业范围固定为当前租户。

### SaaS 尚未确认的规则

以下为演示阶段的保守选择，均不修改 SaaS 角色数据。

| 项目 | 当前实现 |
| --- | --- |
| 状态枚举 | 角色和菜单均要求 `OPERATER_STATUS > 0`。启用值暂沿用 9999，分别由 `role_rules.role_enabled`、`role_rules.menu_enabled` 配置。 |
| 角色数量 | 只处理一个明确角色。零个或多个角色时拒绝，不取并集。 |
| 共享角色 | 默认仅接受本租户角色。包括租户 0 在内的其他归属均需显式配置 `shared_roles`。默认空数组会拒绝仅关联公共角色的账号。 |
| 全项目资格 | `all_project_roles` 默认空数组。只有登录身份具备企业管理员资格且角色在该配置内，才可查本租户全部项目。其余按项目成员范围校验。 |

两个角色数组均使用 `[[角色定义所属租户ID, 角色ID], ...]` 的整数对格式。仅在 SaaS 确认后填写。共享角色即使列入配置，两张授权关联表仍严格限定请求租户。配置文件由服务端维护，修改后需要重启测试进程。菜单变更则在下一次查询时重新读取。

## 文件和场景

| 增量文件 | 作用 |
| --- | --- |
| `backend/utils/project_access.py` | 四表关联、ID 和 CODE 核对、状态与角色归属校验 |
| `backend/utils/project_query.py` | 独立的登录账号与员工绑定检查、项目范围、按钮和字段校验 |
| `backend/resources/sql_permissions/project_queries.json` | 角色配置和 11 个场景的字段映射 |
| `backend/tests/test_project9.py` | 项目范围及菜单、字段、角色验收 |
| `backend/tests/test_project9_four_tables.py` | 仅有四张表的授权测试，以及登录身份与员工归属测试 |
| `backend/tests/run_project9_demo.py` | Qwen3.5 聊天图授权、缺权对照 |
| `docs/project9-merge.md` | 本说明 |

开发版另行同步了 `backend/app.py`、`backend/agent/tools/db_operator.py` 中已有的登录用户 ID 传递和日期、小数边界测试。目标版本已有对应实现，增量包不覆盖这些文件。

| 权限点 | 演示范围 |
| --- | --- |
| 42 | 项目名称、编号、总预算等列表字段 |
| 179 | 人员工时表，含部门 |
| 198 / 207 | 固定资产、无形资产工时表 |
| 227 / 231 / 235 | 成果、结题验收、其他文件单条详情 |
| 240 | 月度七类预算和当月合计 |
| 250 | 人员、固定资产、无形资产三种工时分摊，人员场景含聘用方式 |

保留原有逐字段、查询用途及项目范围限制。详情必须能唯一定位。未开放通用 SQL、个人工资、手机号、身份证号、附件下载或全部 189 条映射。标为 `review: true` 的候选字段仍需业务复核。本模块只约束聊天 SQL 查询。

## 合并、复测和撤回

先在测试工作区核对基线和改动。将解压目录路径赋给 `PKG`，在目标仓库根目录执行。

```bash
PKG=/data4/cyn/releases/xty-project9-20261222
(cd "$PKG" && sha256sum --check SHA256SUMS)
git apply --stat "$PKG/project9.patch"
git apply --check --whitespace=error "$PKG/project9.patch"
git apply --whitespace=error "$PKG/project9.patch"
```

进入原有后端 Python 环境。以下自动化测试使用合成账号与内存夹具。最后一条使用 Qwen3.5-27B，可用 `PROJECT9_TEST_URL`、`PROJECT9_TEST_MODEL` 指定测试模型，不需要业务库登录信息。

```bash
cd backend
python -m unittest discover -s tests -p 'test_project9*.py' -v
python -m unittest discover -s tests -p 'test_*.py'
python tests/run_project9_demo.py
```

用真实测试账号联调时，仅对独立测试进程设置 `XTY_SQL_PERMISSION_MODE=project9`。核对同一用户跨租户、角色变更、仅有父菜单、仅有子按钮、单个按钮撤销及员工换绑。特别核对公共角色、套餐到期、状态枚举和多角色规则。不要将合成数据的测试结论直接当作真实业务验收。

如需撤回，在目标仓库根目录检查后反向应用补丁。切回 `legacy` 会恢复旧 SQL 权限范围，不能将其用于代替本版的按钮权限校验。

```bash
git apply --reverse --check "$PKG/project9.patch"
git apply --reverse "$PKG/project9.patch"
```

## 本轮验收

| 版本 | 权限专项 | 完整后端回归 | Qwen3.5-27B 授权和缺权对照 |
| --- | --- | --- | --- |
| 开发版 | 28/28 | 157/157 | 22/22 |
| 12 月 17 日已合并版本的隔离副本 | 36/36 | 241/241 | 22/22 |

专项已计入各自的完整回归。每个场景各测一次只授目标菜单、一次仅移除目标菜单。授权查询在仅有四张表的 SQLite 夹具中独立验证。项目查询经过真实模型和聊天图，使用模拟业务记录。本轮未运行线上账号、真实浏览器或生产数据库测试。见交付包中的《验收记录.md》和 `chat-results.json`。
