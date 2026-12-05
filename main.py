"""短剧双盘去重、存量迁移与增量追更自动化系统入口。"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path
from typing import Optional

from drama_sync.config import load_config
from drama_sync.history_logger import write_and_push_history
from drama_sync.lock import AlreadyRunningError, acquire_run_lock, write_run_status
from drama_sync.logger import setup_logger
from drama_sync.mailer import build_mail_subject, send_report_email
from drama_sync.openlist_client import OpenListClient
from drama_sync.quota import QuotaLedger
from drama_sync.source_api import SourceApiClient
from drama_sync.sync_engine import RunExecutionResult, SyncEngine
from drama_sync.utils import bytes_to_gb, format_bytes, format_dt, now_cst, today_str


def _install_sighup_guard() -> None:
    """忽略 SIGHUP，确保 SSH 断线不会终止 VPS 上运行的任务。"""
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


def _print_dry_run_summary(result: RunExecutionResult, max_gb: float, max_files: int) -> None:
    print("\n" + "=" * 72)
    print(f"演习模式 (--dry-run) 扫描与规划报告 | 北京时间 {result.date_str}")
    print("=" * 72)
    print(f"状态: {result.stop_reason}")
    print(
        f"双盘库存: 目标归档盘 {result.teldrive_dramas_before} 部 ({result.teldrive_videos_before} 集)｜"
        f"待迁移盘 {result.legacy_dramas_before} 部 ({result.legacy_videos_before} 集, {format_bytes(result.legacy_bytes_before)})"
    )
    print(
        f"今日已用配额: {bytes_to_gb(result.day_written_bytes):.2f} / {max_gb:.2f} GB, "
        f"{result.day_written_files} / {max_files} 集"
    )
    if result.api_probe_report:
        print(
            f"源站探测: catalog={result.api_probe_report.get('catalog_path') or '未命中'}, "
            f"detail={result.api_probe_report.get('detail_path') or '未命中'}"
        )
    print("-" * 72)
    for line in result.dry_run_plan_lines:
        print(line)
    if result.warnings:
        print("-" * 72)
        print("提醒:")
        for w in result.warnings:
            print(f"  * {w}")
    print("=" * 72 + "\n")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="短剧双盘去重、存量迁移与增量追更自动化系统",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演习模式：只扫描对比与推演今日计划，不下载、不写入网盘、不删源文件、不写正式归档日志",
    )
    parser.add_argument(
        "--test-mail",
        action="store_true",
        help="发送一封战报邮件（若与 --dry-run 联用则发送演习测试战报；单独使用则发送演习样例测试邮件）",
    )
    parser.add_argument(
        "--probe-api",
        action="store_true",
        help="仅探测源站 /api/* 路由与返回字段结构",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略同日已完成提示强制续跑（仍严格受当日 15GB / 80集 红线保护）",
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default="",
        help="指定 .env 配置文件路径（默认读取当前项目根目录 .env）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _install_sighup_guard()
    args = build_arg_parser().parse_args(argv)

    project_root = Path(__file__).resolve().parent
    env_path = Path(args.env_file).resolve() if args.env_file else (project_root / ".env")
    config = load_config(project_root=project_root, env_file=env_path)
    config.ensure_local_dirs()

    date_str = today_str(config.tz_name)
    logger = setup_logger(
        log_dir=config.log_dir,
        date_str=date_str,
        tz_name=config.tz_name,
        secrets=config.secret_values(),
        dry_run=args.dry_run or args.probe_api or args.test_mail,
    )

    # 1. 仅探测源站接口
    if args.probe_api:
        if not config.source_api_base or not config.source_app_secret or config.source_app_secret.startswith("replace_with_"):
            logger.error("执行 --probe-api 前请先在 .env 中配置 SOURCE_API_BASE 与 SOURCE_APP_SECRET。")
            return 2
        source_client = SourceApiClient(config, logger)
        report = source_client.probe_endpoints(check_cover=True)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    # 2. 单独测试邮件发送（不连 OpenList 与源站）
    if args.test_mail and not args.dry_run:
        now_str = format_dt(now_cst(config.tz_name))
        sample_result = RunExecutionResult(
            date_str=date_str,
            started_at=now_str,
            ended_at=now_str,
            duration_sec=1.0,
            dry_run=True,
            status="dry_run",
            stop_reason="独立邮件通道测试（--test-mail），验证 SMTP SSL 与 HTML 战报卡片渲染",
            daily_max_bytes=config.daily_max_bytes,
            daily_max_files=config.daily_max_files,
            dry_run_plan_lines=["邮件通道连通性测试：若您能正常看到此 HTML 卡片，说明 SMTP 配置已就绪。"],
        )
        logger.info("准备发送测试邮件: %s", build_mail_subject(sample_result))
        ok = send_report_email(config, sample_result, logger, save_preview_on_dry_run=True)
        return 0 if ok else 1

    # 3. 校验基础运行配置
    errors = config.validate(require_source=False, require_mail=False)
    if errors:
        for err in errors:
            logger.error("配置缺失或无效: %s", err)
        logger.error("请参考 .env.example 复制并填写 .env 后重试。")
        return 2

    if not config.source_api_base or not config.source_app_secret or config.source_app_secret.startswith("replace_with_"):
        logger.warning("未配置有效的 SOURCE_API_BASE / SOURCE_APP_SECRET，本次将跳过源站探测与追更/新剧，仅检查双盘存量。")
        source_client: Optional[SourceApiClient] = None
    else:
        source_client = SourceApiClient(config, logger)

    openlist_client = OpenListClient(config, logger)
    quota = QuotaLedger(config, date_key=date_str)

    # 4. --dry-run 演习模式（无锁冲突、无盘修改、无归档推送）
    if args.dry_run:
        logger.info("========== 启动演习模式 (--dry-run) ==========")
        engine = SyncEngine(config, openlist_client, source_client, quota, logger)
        result = engine.execute(dry_run=True)
        _print_dry_run_summary(result, config.daily_max_gb, config.daily_max_files)
        if args.test_mail:
            send_report_email(config, result, logger, save_preview_on_dry_run=True)
        return 0 if result.status != "error" else 1

    # 5. 正式运行：必须获取文件锁防重入，并防同日重复拉起
    try:
        with acquire_run_lock(config.lock_file_path):
            prev_status = str(quota.today.get("status") or "")
            if not args.force and prev_status in {"completed", "quota_reached", "circuit_broken"}:
                logger.info(
                    "北京时间今日 (%s) 状态已为 [%s]（原因：%s），按防重复规则直接退出；如需继续跑完剩余配额请加 --force。",
                    date_str,
                    prev_status,
                    quota.today.get("stop_reason") or "无",
                )
                return 0

            logger.info("========== 启动短剧双盘同步任务 (%s) ==========", date_str)
            engine = SyncEngine(config, openlist_client, source_client, quota, logger)
            result = engine.execute(dry_run=False)

            try:
                write_and_push_history(config, quota, result, logger)
            except Exception as exc:
                logger.warning("生成/推送每日归档日志异常（不影响发送战报邮件）: %s", exc)

            mail_ok = send_report_email(config, result, logger, save_preview_on_dry_run=False)
            write_run_status(
                config.status_file_path,
                {
                    "state": result.status,
                    "started_at": result.started_at,
                    "ended_at": result.ended_at,
                    "stop_reason": result.stop_reason,
                    "day_written_bytes": result.day_written_bytes,
                    "day_written_files": result.day_written_files,
                    "mail_sent": mail_ok,
                },
            )

            if result.status in {"circuit_broken", "error"}:
                return 1
            return 0
    except AlreadyRunningError as exc:
        logger.info("%s", exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
