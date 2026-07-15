# scdeap-db-util

SCDEAP BI view 配置跨 PostgreSQL 数据库迁移 skill。它只查询源库和目标库，生成供人工审核执行的 SQL 文件，不会自动执行目标库 INSERT。

## Install

将本仓库直接 clone 到目标 agent 的 skill 目录即可。仓库根目录本身就是 skill 根目录。

```powershell
# 通用 / OpenCode
git clone <repo-url> "$HOME\.agents\skills\scdeap-db-util"

# Claude Code
git clone <repo-url> "$HOME\.claude\skills\scdeap-db-util"

# Codex
git clone <repo-url> "$HOME\.codex\skills\scdeap-db-util"
```

安装后重新打开 agent 会话即可使用。

## Dependency

```powershell
python -m pip install -r requirements.txt
```

## Update

```powershell
git -C "$HOME\.agents\skills\scdeap-db-util" pull
```

如果安装在 `.claude\skills` 或 `.codex\skills`，把上面的路径替换成对应目录。

## Layout

```text
SKILL.md
agents/
scripts/
requirements.txt
```

