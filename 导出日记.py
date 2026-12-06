from datetime import date
import os
import tkinter as tk
from tkinter import messagebox
import requests


BASE_URL = "https://nideriji.cn"
LOGIN_URL = f"{BASE_URL}/api/login/"
SYNC_URL = f"{BASE_URL}/api/v2/sync/"
DIARY_BY_IDS_URL = f"{BASE_URL}/api/diary/all_by_ids/{{user_id}}/"
USER_AGENT = "OhApp/3.7 Platform/Web"
REQUEST_TIMEOUT = 30
BATCH_SIZE = 50
WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
LOGIN_ERROR_MESSAGES = {
    1: "参数错误",
    2: "用户不存在或密码错误",
    3: "请求过于频繁",
    4: "用户不存在或密码错误",
    5: "用户已存在",
    6: "Token无效",
    7: "Token已过期",
    8: "验证失败",
    9: "账号已被禁用",
}


def create_session() -> requests.Session:
    """创建直连你的日记服务端的 HTTP 会话。

    禁用系统/环境变量代理，避免本机存在未启动的代理配置时触发 ProxyError。

    Returns:
        requests.Session: 已配置默认请求头的会话对象。
    """
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def login(session: requests.Session, email: str, password: str) -> tuple[str, int]:
    """登录你的日记账号并将认证 Token 写入会话请求头。

    Args:
        session: HTTP 会话对象。
        email: 登录邮箱。
        password: 登录密码。

    Returns:
        tuple[str, int]: 登录成功后的 `(token, user_id)`。

    Raises:
        RuntimeError: 当服务端返回非零错误码或缺少 token/userid 时抛出。
    """
    resp = session.post(
        LOGIN_URL,
        data={"email": email, "password": password},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()

    error_code = payload.get("error", 0)
    if error_code != 0:
        msg = payload.get("msg") or LOGIN_ERROR_MESSAGES.get(error_code, f"登录失败 (错误码: {error_code})")
        raise RuntimeError(msg)

    token = payload["token"]
    user_id = int(payload["userid"])
    session.headers["auth"] = f"token {token}"
    return token, user_id


def sync_diaries(session: requests.Session) -> list[dict]:
    """调用新版同步接口拉取当前用户的全部日记列表。

    Args:
        session: 已通过登录认证的 HTTP 会话对象。

    Returns:
        list[dict]: 当前用户的日记元数据及内容列表（部分长日记可能仅含摘要且 `is_simple=True`）。

    Raises:
        RuntimeError: 当同步接口返回非零错误码时抛出。
    """
    resp = session.post(
        SYNC_URL,
        data={
            "user_config_ts": 0,
            "diaries_ts": 0,
            "readmark_ts": 0,
            "images_ts": 0,
        },
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()

    error_code = payload.get("error", 0)
    if error_code != 0:
        raise RuntimeError(f"同步数据失败 (错误码: {error_code})")

    return payload.get("diaries", [])


def filter_diaries_by_month(
    diaries: list[dict],
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
) -> list[dict]:
    """按起止年月闭区间筛选日记并按日期升序排列。

    Args:
        diaries: 同步接口返回的日记列表。
        start_year: 起始年份。
        start_month: 起始月份（1-12）。
        end_year: 结束年份。
        end_month: 结束月份（1-12）。

    Returns:
        list[dict]: 落在指定年月区间内的日记列表。
    """
    start_ym = (start_year, start_month)
    end_ym = (end_year, end_month)
    matched = []
    for diary in diaries:
        created_date = date.fromisoformat(diary["createddate"])
        if start_ym <= (created_date.year, created_date.month) <= end_ym:
            matched.append(diary)
    matched.sort(key=lambda item: (item["createddate"], item["id"]))
    return matched


def fetch_full_diaries(session: requests.Session, user_id: int, diaries: list[dict]) -> list[dict]:
    """分批补全 `is_simple` 标记日记的完整正文内容。

    新版 `/api/v2/sync/` 对部分日记只返回简化摘要，需要通过
    `/api/diary/all_by_ids/{user_id}/` 按 ID 拉取完整内容。

    Args:
        session: 已通过登录认证的 HTTP 会话对象。
        user_id: 当前登录用户 ID。
        diaries: 待导出的日记列表。

    Returns:
        list[dict]: 已补全完整正文的日记列表。

    Raises:
        RuntimeError: 当批量拉取接口返回非零错误码时抛出。
    """
    simple_diaries = [d for d in diaries if d.get("is_simple")]
    if not simple_diaries:
        return diaries

    full_by_id: dict[int, dict] = {}
    url = DIARY_BY_IDS_URL.format(user_id=user_id)

    for offset in range(0, len(simple_diaries), BATCH_SIZE):
        batch = simple_diaries[offset : offset + BATCH_SIZE]
        diary_ids = ",".join(str(d["id"]) for d in batch)
        resp = session.post(url, data={"diary_ids": diary_ids}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()

        error_code = payload.get("error", 0)
        if error_code != 0:
            raise RuntimeError(f"获取完整日记内容失败 (错误码: {error_code})")

        for item in payload.get("diaries", []):
            full_by_id[item["id"]] = item

    merged = []
    for diary in diaries:
        full_item = full_by_id.get(diary["id"])
        merged.append({**diary, **full_item, "is_simple": False} if full_item else diary)
    return merged


def save_diaries(diaries: list[dict], output_dir: str) -> int:
    """将日记按 `YYYY-MM` 子目录保存为 UTF-8 编码的 txt 文件。

    Args:
        diaries: 已补全内容的日记列表。
        output_dir: 导出根目录。

    Returns:
        int: 实际写入的文件数量。
    """
    used_paths: set[str] = set()
    written = 0

    for diary in diaries:
        created_str = diary["createddate"]
        created_date = date.fromisoformat(created_str)
        weekday = diary.get("weekday") or WEEKDAYS[created_date.weekday()]
        title = diary.get("title") or ""
        if title == "None":
            title = ""
        content = diary.get("content") or ""

        month_dir = os.path.join(output_dir, f"{created_date.year}-{created_date.month:02d}")
        os.makedirs(month_dir, exist_ok=True)

        # 同一天若有多篇日记，附加日记 ID 避免相互覆盖
        file_path = os.path.join(month_dir, f"{created_str}.txt")
        if file_path in used_paths:
            file_path = os.path.join(month_dir, f"{created_str}_{diary['id']}.txt")
        used_paths.add(file_path)

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(f"{created_str} {weekday}\n")
            f.write(f"{title}\n")
            f.write(content)
        written += 1

    return written


def export_diaries_workflow(
    email: str,
    password: str,
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
    output_dir: str | None = None,
) -> int:
    """执行日记导出的完整工作流。

    流程顺序：
    1. 创建直连 HTTP 会话；
    2. 登录并获取认证 Token 与用户 ID；
    3. 调用 `/api/v2/sync/` 同步全部日记索引；
    4. 按起止年月筛选目标日记；
    5. 批量拉取 `is_simple` 日记的完整正文；
    6. 按 `YYYY-MM` 目录落盘保存为 txt 文件。

    Args:
        email: 登录邮箱。
        password: 登录密码。
        start_year: 起始年份。
        start_month: 起始月份（1-12）。
        end_year: 结束年份。
        end_month: 结束月份（1-12）。
        output_dir: 导出根目录，默认为当前工作目录。

    Returns:
        int: 导出的日记篇数。
    """
    target_dir = output_dir or os.getcwd()
    print(f"正在导出 {start_year}-{start_month:02d} 至 {end_year}-{end_month:02d} 日记...")

    session = create_session()
    _, user_id = login(session, email, password)
    print(f"登录成功（用户 ID: {user_id}），正在同步日记列表...")

    all_diaries = sync_diaries(session)
    target_diaries = filter_diaries_by_month(all_diaries, start_year, start_month, end_year, end_month)
    print(f"共找到 {len(target_diaries)} 篇符合时间范围的日记，正在拉取完整内容...")

    full_diaries = fetch_full_diaries(session, user_id, target_diaries)
    count = save_diaries(full_diaries, target_dir)
    print(f"导出完成，共保存 {count} 篇日记到：{target_dir}")
    return count


def build_gui() -> tk.Tk:
    """构建日记导出图形界面。

    Returns:
        tk.Tk: 初始化完成的 Tkinter 根窗口。
    """
    today = date.today()
    root = tk.Tk()
    root.title("【你的日记】导出，仅供学习交流使用，代码完全开源")

    group0 = tk.LabelFrame(root, width=500, height=120)
    group0.grid(row=0, column=0, sticky="n")

    tk.Label(group0, text="邮箱：").grid(row=0, column=0)
    tk.Label(group0, text="密码：").grid(row=1, column=0)
    tk.Label(group0, text="开始年份：").grid(row=2, column=0)
    tk.Label(group0, text="开始月份：").grid(row=3, column=0)
    tk.Label(group0, text="结束年份：").grid(row=4, column=0)
    tk.Label(group0, text="结束月份：").grid(row=5, column=0)

    e_u = tk.Entry(group0, width=40)
    e_u.grid(row=0, column=1, padx=10, pady=10)
    e_ps = tk.Entry(group0, width=40, show="*")
    e_ps.grid(row=1, column=1, padx=10, pady=10)
    e_sy = tk.Entry(group0, width=40)
    e_sy.grid(row=2, column=1, padx=10, pady=10)
    e_sm = tk.Entry(group0, width=40)
    e_sm.grid(row=3, column=1, padx=10, pady=10)
    e_ey = tk.Entry(group0, width=40)
    e_ey.grid(row=4, column=1, padx=10, pady=10)
    e_em = tk.Entry(group0, width=40)
    e_em.grid(row=5, column=1, padx=10, pady=10)

    e_sy.insert(0, "2020")
    e_sm.insert(0, "1")
    e_ey.insert(0, str(today.year))
    e_em.insert(0, str(today.month))

    def on_confirm() -> None:
        """响应确认按钮点击，触发日记导出并展示结果。"""
        try:
            count = export_diaries_workflow(
                email=e_u.get().strip(),
                password=e_ps.get(),
                start_year=int(e_sy.get().strip()),
                start_month=int(e_sm.get().strip()),
                end_year=int(e_ey.get().strip()),
                end_month=int(e_em.get().strip()),
            )
            messagebox.showinfo("导出完成", f"导出完成，共保存 {count} 篇日记到：\n{os.getcwd()}")
        except Exception as exc:
            print("导出失败：", exc)
            messagebox.showerror("导出失败", str(exc))

    tk.Button(group0, text="确认", command=on_confirm, width=10, height=3).grid(row=6, column=0)
    tk.Button(group0, text="退出", command=root.destroy, width=10, height=3).grid(row=6, column=1)
    return root


if __name__ == "__main__":
    app = build_gui()
    app.mainloop()
