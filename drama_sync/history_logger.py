"""每日按北京时间建档的 Markdown 归档日志生成与 Git 自动推送保活模块。"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from .config import AppConfig
from .logger import sanitize_public_text, sanitize_text
from .quota import QuotaLedger
from .sync_engine import RunExecutionResult
from .utils import bytes_to_gb, format_bytes, format_duration, format_episode_ranges


_STATUS_LABEL = {
    "completed": "正常完成",
    "quota_reached": "达到每日配额上限安全收工",
    "circuit_broken": "触发防封号/限流熔断停止",
    "error": "执行异常中断",
    "dry_run": "演习模式",
}


def render_daily_history_markdown(
    config: AppConfig,
    quota: QuotaLedger,
    result: RunExecutionResult,
) -> str:
    """生成仅含脱敏统计信息的每日归档日志 Markdown。"""
    day = quota.today
    runs: List[Dict[str, Any]] = day.get("runs") or []
    first_start = runs[0]["started_at"] if runs else result.started_at
    last_end = runs[-1]["ended_at"] if runs else result.ended_at
    total_dur_sec = sum(float(r.get("duration_sec") or 0.0) for r in runs) or result.duration_sec

    day_bytes = int(day.get("written_bytes") or 0)
    day_files = int(day.get("written_files") or 0)
    gb_pct = min(100.0, (day_bytes / config.daily_max_bytes) * 100.0)
    files_pct = min(100.0, (day_files / config.daily_max_files) * 100.0)

    new_dramas: Dict[str, Dict[str, Any]] = day.get("new_dramas") or {}
    updated_dramas: Dict[str, Dict[str, Any]] = day.get("updated_dramas") or {}
    legacy_migrated: Dict[str, Dict[str, Any]] = day.get("legacy_migrated") or {}

    colocated_migrated_eps = sum(len(v.get("migrated_episodes") or []) for v in updated_dramas.values())
    tier1_new_eps = sum(len(v.get("new_episodes") or []) for v in updated_dramas.values())
    tier2_migrated_eps = sum(len(v.get("episodes") or []) for v in legacy_migrated.values())
    tier3_new_eps = sum(len(v.get("episodes") or []) for v in new_dramas.values())
    total_from_onedrive = colocated_migrated_eps + tier2_migrated_eps
    total_from_source = tier1_new_eps + tier3_new_eps

    lines: List[str] = []
    lines.append(f"# 短剧同步归档日志 ({result.date_str})")
    lines.append("")
    lines.append("## 1. 执行概览")
    lines.append(f"- **执行日期（北京时间）**：`{result.date_str}`")
    lines.append(f"- **起止时间**：`{first_start}` ~ `{last_end}`（当日累计耗时 `{format_duration(total_dur_sec)}`）")
    lines.append(f"- **最终状态**：`{_STATUS_LABEL.get(result.status, result.status)}`")
    lines.append(f"- **收工原因**：{result.stop_reason}")
    lines.append("")

    # 新增内容
    lines.append("## 2. 新增内容（第三优先级：新剧补齐）")
    if new_dramas:
        total_new_eps = sum(len(v.get("episodes") or []) for v in new_dramas.values())
        total_new_bytes = sum(int(v.get("bytes") or 0) for v in new_dramas.values())
        lines.append(f"共新增 **{len(new_dramas)}** 部剧，合计 **{total_new_eps}** 集（**{bytes_to_gb(total_new_bytes):.2f} GB**）：")
        lines.append("")
        lines.append("| 剧名 | 新增集数范围 | 集数 | 写入体积 |")
        lines.append("| :--- | :--- | :---: | :---: |")
        for title, info in sorted(new_dramas.items()):
            eps = info.get("episodes") or []
            lines.append(
                f"| {title} | {format_episode_ranges(eps)} | {len(eps)} | {format_bytes(int(info.get('bytes') or 0))} |"
            )
    else:
        lines.append("- 今日暂无新剧入库。")
    lines.append("")

    # 更新内容
    lines.append("## 3. 更新内容（第一优先级：连载追更与顺带合拢）")
    if updated_dramas:
        lines.append("| 剧名 | 源站追更新集 | 顺带合拢老盘集数 | 写入体积 |")
        lines.append("| :--- | :--- | :--- | :---: |")
        for title, info in sorted(updated_dramas.items()):
            new_eps = info.get("new_episodes") or []
            mig_eps = info.get("migrated_episodes") or []
            new_label = format_episode_ranges(new_eps)
            if not new_eps and mig_eps:
                new_label = "暂未下载（合拢先达上限）"
            lines.append(
                f"| {title} | {new_label} | {format_episode_ranges(mig_eps)} | {format_bytes(int(info.get('bytes') or 0))} |"
            )
    else:
        lines.append("- 今日暂无连载剧追更或合拢操作。")
    lines.append("")

    # 存量搬运
    lines.append("## 4. 存量搬运（第二优先级：老存货迁移）")
    if legacy_migrated:
        total_leg_eps = sum(len(v.get("episodes") or []) for v in legacy_migrated.values())
        total_leg_bytes = sum(int(v.get("bytes") or 0) for v in legacy_migrated.values())
        lines.append(
            f"共搬运 **{len(legacy_migrated)}** 部存量短剧，合计 **{total_leg_eps}** 集（**{bytes_to_gb(total_leg_bytes):.2f} GB**）："
        )
        lines.append("")
        lines.append("| 剧名 | 搬运集数范围 | 集数 | 迁移体积 |")
        lines.append("| :--- | :--- | :---: | :---: |")
        for title, info in sorted(legacy_migrated.items()):
            eps = info.get("episodes") or []
            extras = info.get("extra_files") or []
            range_label = format_episode_ranges(eps) if eps else (f"其他视频 {len(extras)} 个" if extras else "无")
            count_label = len(eps) if eps else len(extras)
            lines.append(
                f"| {title} | {range_label} | {count_label} | {format_bytes(int(info.get('bytes') or 0))} |"
            )
    elif colocated_migrated_eps > 0:
        lines.append(
            f"- 今日共从 OneDrive 搬运 **{colocated_migrated_eps}** 集老存货（均属于第 3 节连载剧「顺带合拢」；因配额用满，尚未轮到纯老存货队列）。"
        )
    else:
        lines.append("- 今日暂无老存货搬运。")
    lines.append("")

    # 配额与库存快照
    lines.append("## 5. 配额与双盘库存快照")
    lines.append(
        f"- **今日 TG 写入体积**：`{bytes_to_gb(day_bytes):.2f} GB / {config.daily_max_gb:.2f} GB`（占上限 `{gb_pct:.1f}%`）"
    )
    lines.append(
        f"- **今日 TG 写入视频文件数**：`{day_files} / {config.daily_max_files} 集`（占上限 `{files_pct:.1f}%`）"
    )
    lines.append(
        f"- **今日视频来源拆分**：OneDrive 存货搬运 **{total_from_onedrive}** 集（顺带合拢 {colocated_migrated_eps} + 纯存货 {tier2_migrated_eps}）｜源站新集下载 **{total_from_source}** 集（追更 {tier1_new_eps} + 新剧 {tier3_new_eps}）"
    )
    lines.append(
        f"- **目标归档盘当前库存**：`{result.teldrive_dramas_after}` 部剧 / `{result.teldrive_videos_after}` 集视频"
    )
    lines.append(
        f"- **存量待迁移盘剩余库存**：`{result.legacy_dramas_after}` 部剧 / `{result.legacy_videos_after}` 集视频（约 `{format_bytes(result.legacy_bytes_after)}`）"
    )

    if result.dedup_cleaned:
        lines.append("")
        lines.append("### 目标盘已存在冗余清理")
        for item in result.dedup_cleaned[:30]:
            lines.append(f"- {item}")

    if result.warnings:
        lines.append("")
        lines.append("### 异常与跳过提醒")
        for warn in result.warnings[:30]:
            lines.append(f"- {warn}")

    if len(runs) > 1:
        lines.append("")
        lines.append("### 当日分段运行记录")
        for idx, run in enumerate(runs, start=1):
            lines.append(
                f"{idx}. `{run['started_at']}` ~ `{run['ended_at']}`｜状态：`{_STATUS_LABEL.get(run['status'], run['status'])}`｜{run['stop_reason']}"
            )

    lines.append("")
    raw_md = "\n".join(lines)
    return sanitize_public_text(
        raw_md,
        secrets=config.secret_values(),
        urls_or_hosts=[config.source_api_base, config.openlist_base_url, config.smtp_host],
        emails=[config.smtp_user, config.smtp_from, *config.smtp_to],
    )


def write_and_push_history(
    config: AppConfig,
    quota: QuotaLedger,
    result: RunExecutionResult,
    logger: logging.Logger,
) -> Path:
    """生成/更新 history/YYYY-MM-DD.md 并在开启 GIT_AUTO_PUSH 时推送到 GitHub。"""
    config.history_dir.mkdir(parents=True, exist_ok=True)
    history_file = config.history_dir / f"{result.date_str}.md"
    markdown = render_daily_history_markdown(config, quota, result)
    history_file.write_text(markdown, encoding="utf-8")
    logger.info("已生成每日归档日志: %s", history_file)

    if not config.git_auto_push:
        logger.info("GIT_AUTO_PUSH=false，跳过自动提交与推送。")
        return history_file

    repo_dir = config.project_root
    if not (repo_dir / ".git").exists():
        logger.warning("当前目录未初始化 Git 仓库，跳过每日日志自动推送。")
        return history_file
    if not shutil.which("git"):
        logger.warning("系统未安装 git 命令，跳过每日日志自动推送。")
        return history_file

    secrets = config.secret_values()
    askpass_path: Path | None = None
    git_env = dict(os.environ)
    git_env["GIT_TERMINAL_PROMPT"] = "0"

    if config.git_push_token:
        fd, raw_path = tempfile.mkstemp(prefix="git_askpass_", suffix=".sh")
        askpass_path = Path(raw_path)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(
                "#!/usr/bin/env sh\n"
                "case \"$1\" in\n"
                "  *Username*|*username*) printf '%s\\n' 'x-access-token' ;;\n"
                "  *) printf '%s\\n' \"$GIT_PUSH_TOKEN_SECRET\" ;;\n"
                "esac\n"
            )
        os.chmod(askpass_path, 0o700)
        git_env["GIT_ASKPASS"] = str(askpass_path)
        git_env["GIT_PUSH_TOKEN_SECRET"] = config.git_push_token

    def _run_git(args: List[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            env=git_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if check and proc.returncode != 0:
            err = sanitize_text((proc.stderr or proc.stdout or "").strip(), secrets)
            raise RuntimeError(f"git {' '.join(args)} 失败: {err}")
        return proc

    try:
        if (repo_dir / ".git" / "rebase-merge").exists() or (repo_dir / ".git" / "rebase-apply").exists():
            _run_git(["rebase", "--abort"], check=False)

        if _run_git(["config", "user.name"], check=False).returncode != 0:
            _run_git(["config", "user.name", "drama-sync-bot"], check=True)
        if _run_git(["config", "user.email"], check=False).returncode != 0:
            _run_git(["config", "user.email", "drama-sync-bot@users.noreply.github.com"], check=True)

        rel_history_dir = str(config.history_dir.relative_to(repo_dir))
        _run_git(["add", rel_history_dir], check=True)
        diff_proc = _run_git(["diff", "--cached", "--quiet"], check=False)
        if diff_proc.returncode == 0:
            logger.info("归档日志 %s 无新增变更，无需提交。", rel_history_dir)
            return history_file

        commit_msg = f"chore(history): 归档 {result.date_str} 短剧同步日志"
        _run_git(["commit", "-m", commit_msg], check=True)

        # pull --rebase 再 push，避免远端有其他提交导致冲突；若变基冲突则立即 abort 防止仓库卡死
        pull_proc = _run_git(["pull", "--rebase", config.git_remote, config.git_branch], check=False)
        if pull_proc.returncode != 0:
            err = sanitize_public_text(
                (pull_proc.stderr or pull_proc.stdout or "").strip(),
                secrets=secrets,
                urls_or_hosts=[config.source_api_base, config.openlist_base_url, config.smtp_host],
                emails=[config.smtp_user, config.smtp_from, *config.smtp_to],
            )
            if (repo_dir / ".git" / "rebase-merge").exists() or (repo_dir / ".git" / "rebase-apply").exists():
                _run_git(["rebase", "--abort"], check=False)
            logger.warning("git pull --rebase 未成功（已中止变基恢复工作区，将尝试直接推送）: %s", err)

        _run_git(["push", config.git_remote, config.git_branch], check=True)
        logger.info("已成功推送每日归档日志到 %s/%s。", config.git_remote, config.git_branch)
    except Exception as exc:
        logger.warning(
            "Git 自动提交推送日志失败（不影响本地归档文件）: %s",
            sanitize_public_text(
                str(exc),
                secrets=secrets,
                urls_or_hosts=[config.source_api_base, config.openlist_base_url, config.smtp_host],
                emails=[config.smtp_user, config.smtp_from, *config.smtp_to],
            ),
        )
    finally:
        if askpass_path and askpass_path.exists():
            askpass_path.unlink(missing_ok=True)

    return history_file
