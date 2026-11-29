"""2026-11-29 会议 283 摘要污染回归守卫。

MiniMax 有时只返回 ThinkingBlock，extract_text_from_response 会回退取
thinking；一段“我要怎么写摘要”的英文 meta 曾被写入 meetings.summary。
_consolidate_summaries 必须识别并回退到分块拼接/事实摘要。
"""
import os

os.environ.setdefault("SKIP_DB_SETUP", "1")

from app.services.meeting_analysis_service import MeetingAnalysisService


def test_rejects_english_thinking_block():
    text = (
        "We need answer only integrated summary body, Chinese, 3-6 sentences, "
        "no markdown. Need cover background, discussion process and conclusions."
    )
    assert MeetingAnalysisService._is_invalid_summary(text) is True


def test_rejects_chinese_prompt_echo():
    text = "下面是同一场会议按时间顺序分块分析得到的若干段摘要。请把它们整合成【一段】连贯的中文会议摘要。"
    assert MeetingAnalysisService._is_invalid_summary(text) is True


def test_accepts_real_chinese_summary():
    text = (
        "本次组会围绕实验系统建设、无人水面艇识别和论文修改展开。"
        "韩重阳汇报了系统搭建进展，张宏魁汇报了设备测试与论文修改情况。"
        "王天志确定了第一阶段的识别路线，并要求补充成年鱼耗氧率文献和回归分析。"
    )
    assert MeetingAnalysisService._is_invalid_summary(text) is False