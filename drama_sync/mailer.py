"""北京时间 HTML 卡片式执行战报邮件通知模块。"""

from __future__ import annotations

import html
import logging
import smtplib
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Any, Dict, List

from .config import AppConfig
from .logger import sanitize_text
from .sync_engine import RunExecutionResult
from .utils import bytes_to_gb, format_bytes, format_episode_ranges


def build_mail_subject(result: RunExecutionResult) -> str:
    """严格按规范生成邮件标题。"""
    written_gb = bytes_to_gb(result.day_written_bytes if not result.dry_run else result.run_written_bytes)
    written_files = result.day_written_files if not result.dry_run else result.run_written_files
    if result.dry_run:
        return f"[短剧同步日报][演习测试] {result.date_str} 完成｜预计 {written_gb:.2f} GB ({written_files} 集)"
    if result.is_alert:
        return f"[短剧同步告警] {result.date_str} 异常/熔断｜写入 {written_gb:.2f} GB ({written_files} 集)"
    return f"[短剧同步日报] {result.date_str} 完成｜写入 {written_gb:.2f} GB ({written_files} 集)"


def _render_table_rows(items: List[List[str]], empty_text: str, col_count: int) -> str:
    if not items:
        return f'<tr><td colspan="{col_count}" style="padding:12px;color:#64748b;text-align:center;">{html.escape(empty_text)}</td></tr>'
    rows: List[str] = []
    for row in items:
        cells = "".join(
            f'<td style="padding:10px 12px;border-top:1px solid #e2e8f0;font-size:13px;color:#1e293b;">{html.escape(str(c))}</td>'
            for c in row
        )
        rows.append(f"<tr>{cells}</tr>")
    return "\n".join(rows)


def render_html_report(config: AppConfig, result: RunExecutionResult) -> str:
    """渲染移动端与桌面端友好的 HTML 卡片战报。"""
    is_alert = result.is_alert
    is_dry = result.dry_run
    banner_color = "#dc2626" if is_alert else ("#2563eb" if is_dry else "#0f766e")
    badge_text = "告警 / 熔断" if is_alert else ("演习测试" if is_dry else "已完成")

    day_bytes = result.day_written_bytes
    day_files = result.day_written_files
    gb_pct = min(100.0, (day_bytes / max(1, config.daily_max_bytes)) * 100.0)
    files_pct = min(100.0, (day_files / max(1, config.daily_max_files)) * 100.0)

    new_rows: List[List[str]] = []
    for title, info in sorted(result.new_dramas.items()):
        eps = info.get("episodes") or []
        new_rows.append([title, format_episode_ranges(eps), f"{len(eps)} 集", format_bytes(int(info.get("bytes") or 0))])

    update_rows: List[List[str]] = []
    for title, info in sorted(result.updated_dramas.items()):
        new_eps = info.get("new_episodes") or []
        mig_eps = info.get("migrated_episodes") or []
        new_label = format_episode_ranges(new_eps)
        if not new_eps and mig_eps:
            new_label = "暂未下载（合拢先达上限）"
        update_rows.append(
            [
                title,
                new_label,
                format_episode_ranges(mig_eps),
                format_bytes(int(info.get("bytes") or 0)),
            ]
        )

    legacy_rows: List[List[str]] = []
    for title, info in sorted(result.legacy_migrated.items()):
        eps = info.get("episodes") or []
        extras = info.get("extra_files") or []
        range_label = format_episode_ranges(eps) if eps else (f"其他视频 {len(extras)} 个" if extras else "无")
        count_label = len(eps) if eps else len(extras)
        legacy_rows.append([title, range_label, f"{count_label} 集", format_bytes(int(info.get("bytes") or 0))])

    colocated_migrated_eps = sum(len(v.get("migrated_episodes") or []) for v in result.updated_dramas.values())
    tier1_new_eps = sum(len(v.get("new_episodes") or []) for v in result.updated_dramas.values())
    tier2_migrated_eps = sum(len(v.get("episodes") or []) for v in result.legacy_migrated.values())
    tier3_new_eps = sum(len(v.get("episodes") or []) for v in result.new_dramas.values())
    total_from_onedrive = colocated_migrated_eps + tier2_migrated_eps
    total_from_source = tier1_new_eps + tier3_new_eps
    legacy_empty_text = (
        f"本次从 OneDrive 共搬运 {colocated_migrated_eps} 集老存货（均属于上表连载剧「顺带合拢」；配额已满，尚未轮到纯老存货队列）"
        if colocated_migrated_eps > 0
        else "本次无存量搬运"
    )

    alerts_list = result.warnings + result.dedup_cleaned
    alerts_html = ""
    if alerts_list:
        lis = "".join(f"<li style='margin-bottom:4px;'>{html.escape(item)}</li>" for item in alerts_list[:20])
        alerts_html = f"""
        <div style="margin-top:20px;padding:14px 16px;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;">
          <div style="font-weight:700;font-size:14px;color:#92400e;margin-bottom:8px;">异常 / 跳过 / 冗余清理提醒</div>
          <ul style="margin:0;padding-left:18px;color:#78350f;font-size:13px;">{lis}</ul>
        </div>
        """

    dry_plan_html = ""
    if result.dry_run_plan_lines:
        plan_lis = "".join(f"<div style='margin-bottom:4px;'>{html.escape(line)}</div>" for line in result.dry_run_plan_lines)
        dry_plan_html = f"""
        <div style="margin-top:20px;padding:14px 16px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;">
          <div style="font-weight:700;font-size:14px;color:#1e40af;margin-bottom:8px;">演习推演明细</div>
          <div style="font-size:13px;color:#1e3a8a;line-height:1.6;">{plan_lis}</div>
        </div>
        """

    raw_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1.0" />
<title>{html.escape(build_mail_subject(result))}</title>
</head>
<body style="margin:0;padding:24px 12px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#0f172a;">
  <div style="max-width:720px;margin:0 auto;background:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 4px 18px rgba(15,23,42,0.08);">
    <div style="background:{banner_color};padding:22px 24px;color:#ffffff;">
      <div style="display:inline-block;background:rgba(255,255,255,0.2);padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;margin-bottom:8px;">{badge_text}</div>
      <h1 style="margin:0;font-size:20px;line-height:1.4;">短剧双盘同步与追更战报（{html.escape(result.date_str)}）</h1>
      <div style="margin-top:6px;font-size:13px;opacity:0.92;">起止时间（北京时间）：{html.escape(result.started_at)} ~ {html.escape(result.ended_at)}（耗时 {html.escape(result.duration_human)}）</div>
    </div>

    <div style="padding:22px 24px;">
      <div style="padding:12px 16px;background:#f8fafc;border-left:4px solid {banner_color};border-radius:6px;font-size:14px;color:#334155;">
        <strong>收工原因：</strong>{html.escape(result.stop_reason)}
      </div>

      <h2 style="margin:22px 0 10px;font-size:15px;color:#0f172a;">双盘库存概览</h2>
      <div style="display:flex;gap:12px;flex-wrap:wrap;">
        <div style="flex:1;min-width:220px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px;">
          <div style="font-size:12px;color:#64748b;">目标归档盘（TG）</div>
          <div style="margin-top:6px;font-size:20px;font-weight:700;color:#0f172a;">{result.teldrive_dramas_after} 部剧</div>
          <div style="margin-top:4px;font-size:13px;color:#475569;">共 {result.teldrive_videos_after} 集视频</div>
        </div>
        <div style="flex:1;min-width:220px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px;">
          <div style="font-size:12px;color:#64748b;">存量待迁移盘（OneDrive）</div>
          <div style="margin-top:6px;font-size:20px;font-weight:700;color:#0f172a;">{result.legacy_dramas_after} 部剧</div>
          <div style="margin-top:4px;font-size:13px;color:#475569;">剩余 {result.legacy_videos_after} 集（约 {html.escape(format_bytes(result.legacy_bytes_after))}）</div>
        </div>
      </div>

      <h2 style="margin:22px 0 10px;font-size:15px;color:#0f172a;">今日 TG 防封号配额使用率</h2>
      <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px;">
        <div style="font-size:13px;margin-bottom:6px;">
          写入体积：<strong>{bytes_to_gb(day_bytes):.2f} GB</strong> / {config.daily_max_gb:.2f} GB（{gb_pct:.1f}%）
        </div>
        <div style="height:8px;background:#e2e8f0;border-radius:999px;overflow:hidden;margin-bottom:12px;">
          <div style="width:{gb_pct:.1f}%;height:100%;background:{banner_color};"></div>
        </div>
        <div style="font-size:13px;margin-bottom:6px;">
          写入视频数：<strong>{day_files} 集</strong> / {config.daily_max_files} 集（{files_pct:.1f}%）
        </div>
        <div style="height:8px;background:#e2e8f0;border-radius:999px;overflow:hidden;">
          <div style="width:{files_pct:.1f}%;height:100%;background:{banner_color};"></div>
        </div>
        <div style="margin-top:10px;padding-top:10px;border-top:1px dashed #cbd5e1;font-size:13px;color:#334155;">
          本次视频来源统计：<strong>OneDrive 存货搬运 {total_from_onedrive} 集</strong>（顺带合拢 {colocated_migrated_eps} 集 + 纯存货 {tier2_migrated_eps} 集）｜<strong>源站新集下载 {total_from_source} 集</strong>（追更 {tier1_new_eps} 集 + 新剧 {tier3_new_eps} 集）
        </div>
      </div>

      <h2 style="margin:22px 0 10px;font-size:15px;color:#0f172a;">第一优先级：连载剧追更与合拢</h2>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
        <thead style="background:#f8fafc;">
          <tr>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">剧名</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">追更新集</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">顺带合拢老盘集数</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">体积</th>
          </tr>
        </thead>
        <tbody>
          {_render_table_rows(update_rows, "本次无连载追更", 4)}
        </tbody>
      </table>

      <h2 style="margin:22px 0 10px;font-size:15px;color:#0f172a;">第二优先级：老存货迁移（OneDrive → TG）</h2>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
        <thead style="background:#f8fafc;">
          <tr>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">剧名</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">搬运集数范围</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">集数</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">体积</th>
          </tr>
        </thead>
        <tbody>
          {_render_table_rows(legacy_rows, legacy_empty_text, 4)}
        </tbody>
      </table>

      <h2 style="margin:22px 0 10px;font-size:15px;color:#0f172a;">第三优先级：新剧补齐入库</h2>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
        <thead style="background:#f8fafc;">
          <tr>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">剧名</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">新增集数范围</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">集数</th>
            <th style="padding:10px 12px;text-align:left;font-size:12px;color:#475569;">体积</th>
          </tr>
        </thead>
        <tbody>
          {_render_table_rows(new_rows, "本次无新剧入库", 4)}
        </tbody>
      </table>

      {dry_plan_html}
      {alerts_html}
    </div>
  </div>
</body>
</html>
"""
    return sanitize_text(raw_html, config.secret_values())


def send_report_email(
    config: AppConfig,
    result: RunExecutionResult,
    logger: logging.Logger,
    save_preview_on_dry_run: bool = False,
) -> bool:
    """发送北京时间 HTML 战报邮件。"""
    subject = sanitize_text(build_mail_subject(result), config.secret_values())
    html_body = render_html_report(config, result)

    if save_preview_on_dry_run:
        preview_path = config.log_dir / f"mail_preview_{result.date_str}.html"
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_text(html_body, encoding="utf-8")
        logger.info("已保存 HTML 邮件战报预览文件: %s", preview_path)

    if not config.mail_enabled:
        logger.info("MAIL_ENABLED=false，跳过发送战报邮件。")
        return False

    missing = config.validate(require_source=False, require_mail=True)
    if missing:
        logger.warning("邮件配置不完整，跳过发送邮件：%s", "；".join(missing))
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr(("短剧自动同步助手", config.smtp_from or config.smtp_user))
    msg["To"] = ", ".join(config.smtp_to)
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        if config.smtp_use_ssl:
            with smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=30) as server:
                server.login(config.smtp_user, config.smtp_pass)
                server.sendmail(config.smtp_from or config.smtp_user, config.smtp_to, msg.as_string())
        else:
            with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=30) as server:
                server.ehlo()
                server.starttls()
                server.login(config.smtp_user, config.smtp_pass)
                server.sendmail(config.smtp_from or config.smtp_user, config.smtp_to, msg.as_string())
        logger.info("战报邮件已成功发送至 %d 位收件人。", len(config.smtp_to))
        return True
    except Exception as exc:
        logger.warning("发送战报邮件失败: %s", sanitize_text(str(exc), config.secret_values()))
        return False
