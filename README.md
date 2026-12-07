# 折页书扫描倒序校正台

折页书正背面已扫齐，但移叠时可能把**连续几张倒了序**。本应用用 Flask + SQLite
保存一册书的拼版表、正背两份扫描 CSV 和馆员的“同张确认”，并求出**倒转次数最少**
的校正方案。

## 领域模型

- 一册至多 **80 张印张**，拼版表按正确叠次列出每张印张正面左/右、背面左/右页码。
- 正、背两份扫描表按**实扫顺序逐面**记录扫描号与已辨认的左/右页码；未辨认留空。
- 事故只会把一个连续叠次段整体倒序，因此每侧允许的动作只有：
  **保持原序**（代价 0）或**倒转一个连续段**（代价 1）。
- 校正后必须同时满足：
  1. 每个已辨认页码与拼版表同位置印张的对应面页码一致；
  2. 馆员确认的同一张正/背扫描，校正后落在同一叠次位置。
- 目标为正背两侧倒转次数之和最小（最优代价 ∈ {0,1,2}）。
- 最优方案不唯一时，给出**两个具体方案**供人工翻检，系统不自动下发校正清单。
- 新的同张确认若导致无解：**退回该确认（不落库）**，原试算结果照常可用。
- 每次试算在单事务内取资料快照并随结果保存：**一份结果只使用起算时的资料**。

## 目录结构

```
app/
  solver.py     纯函数求解器（候选枚举 + 签名分组求最优，无 Flask 依赖）
  db.py         SQLite 连接、建表与数据访问
  csvio.py      拼版表/扫描表 CSV 解析（支持中英文表头）
  seed.py       可试跑样例（8 印张，正面第 3–5 面倒序）
  app.py        Flask 路由
  templates/    Jinja 页面
tests/          pytest：求解器 13 例、CSV 8 例、端到端 7 例
run.py          应用入口（gunicorn run:app）
Dockerfile / docker-compose.yml / docker-entrypoint.sh
```

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
# 容器首次启动自动写入一册试跑样例（库内已有数据时跳过）
```

SQLite 库文件挂载在宿主机 `./data/foldout.db`。不想要自动样例时，把
`docker-compose.yml` 里的 `SEED_SAMPLE` 改为 `"0"`。

## 本地直接运行

```bash
python3 -m venv .venv
.venv/bin/python get-pip.py        # 若系统 Python 无 pip（Debian 精简镜像）
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m app.seed       # 可选：写入样例
.venv/bin/flask --app run.py run --debug
```

## 自测

```bash
.venv/bin/python -m pytest -q
```

## CSV 格式

拼版表（页码不允许空，印张号从 1 连续编号）：

```csv
sheet_no,fl,fr,bl,br
1,32,1,2,31
2,30,3,4,29
```

扫描表（未辨认的左右页码留空，扫描号同侧唯一）：

```csv
scan_no,recognized_l,recognized_r
F1,32,1
F2,,
```

表头同时支持中文：`印张号/正面左/正面右/背面左/背面右`、`扫描号/已辨左/已辨右`。
页面上既支持文件上传，也支持直接粘贴 CSV 文本。

## 求解算法要点

1. 每侧枚举原序与所有 O(n²) 个连续段倒转（n≤80，最多 3161 个/侧），
   用已辨页码过滤出与拼版表相容的候选。
2. 对每个候选计算“同张确认签名”：本侧各条确认扫描校正后所处的位置。
   倒转段是对合置换，`perm[原位置]` 即落点；正背签名逐元相等 ⇔ 每条确认两面同位置。
3. 按签名分组、组内只留最低代价候选，取两侧签名交集里总代价最小者；
   最优不唯一时按确定性顺序输出前两个具体方案。
