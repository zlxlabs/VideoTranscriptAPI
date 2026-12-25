"""
Test raw export functionality
测试原始文件导出功能
"""
import sys
import os

# Add project root to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../..')))

from src.video_transcript_api.api.routes.views import sanitize_filename, generate_download_filename


def test_sanitize_filename():
    """Test filename sanitization function"""
    assert _run_sanitize_filename_cases()


def _run_sanitize_filename_cases():
    """实际断言文件名清洗行为（__main__ 脚本入口需要 bool 算退出码）"""
    print("Testing filename sanitization...")

    test_cases = [
        # (input, expected_output)
        ("Normal Title", "Normal Title"),
        ("Title with / slash", "Title with _ slash"),
        ("Title with : colon", "Title with _ colon"),
        ("Title with <> brackets", "Title with __ brackets"),
        ("Title with \"quotes\"", "Title with _quotes_"),
        ("Title with \\backslash", "Title with _backslash"),
        ("Title with |pipe", "Title with _pipe"),
        ("Title with ?question", "Title with _question"),
        ("Title with *asterisk", "Title with _asterisk"),
        ("   Leading and trailing spaces   ", "Leading and trailing spaces"),
        ("...dots...", "dots"),
        ("", "未命名"),
        ("中文标题", "中文标题"),
        ("Mixed 中英文 Title", "Mixed 中英文 Title"),
    ]

    passed = 0
    failed = 0

    for input_str, expected in test_cases:
        result = sanitize_filename(input_str)
        if result == expected:
            print(f"[PASS] '{input_str}' -> '{result}'")
            passed += 1
        else:
            print(f"[FAIL] '{input_str}' -> Expected: '{expected}', Got: '{result}'")
            failed += 1

    print(f"\nSanitize filename tests: {passed} passed, {failed} failed\n")
    return failed == 0


def test_generate_download_filename():
    """Test download filename generation function"""
    assert _run_generate_download_filename_cases()


def _run_generate_download_filename_cases():
    """实际断言下载文件名生成行为（__main__ 脚本入口需要 bool 算退出码）"""
    print("Testing download filename generation...")

    test_cases = [
        # (title, platform, content_type, expected_output)
        ("深度学习入门", "bilibili", "calibrated", "深度学习入门-校对文本-哔哩哔哩.txt"),
        ("Python Tutorial", "youtube", "summary", "Python Tutorial-总结文本-YouTube.txt"),
        ("短视频", "douyin", "transcript", "短视频-原始转录-抖音.txt"),
        ("美食分享", "xiaohongshu", "calibrated", "美食分享-校对文本-小红书.txt"),
        ("播客节目", "xiaoyuzhou", "calibrated", "播客节目-校对文本-小宇宙.txt"),
        ("本地文件", "generic", "calibrated", "本地文件-校对文本-自定义.txt"),
        # 长标题测试
        ("这是一个非常非常非常非常非常非常非常非常非常非常长的标题" * 2, "bilibili", "calibrated",
         "这是一个非常非常非常非常非常非常非常非常非常非常长的标题这是一个非常非常非常非常非常非常非常非常非常非常长的标题...-校对文本-哔哩哔哩.txt"),
        # 特殊字符测试
        ("Title with / and :", "youtube", "calibrated", "Title with _ and _-校对文本-YouTube.txt"),
    ]

    passed = 0
    failed = 0

    for title, platform, content_type, expected in test_cases:
        result = generate_download_filename(title, platform, content_type)
        # 对于长标题，只检查前缀和后缀
        if len(title) > 50:
            if result.endswith("-校对文本-哔哩哔哩.txt") and "..." in result:
                print(f"[PASS] Long title -> '{result[:30]}...'")
                passed += 1
            else:
                print(f"[FAIL] Long title -> '{result}'")
                failed += 1
        else:
            if result == expected:
                print(f"[PASS] '{title}' ({platform}, {content_type}) -> '{result}'")
                passed += 1
            else:
                print(f"[FAIL] '{title}' ({platform}, {content_type})")
                print(f"  Expected: '{expected}'")
                print(f"  Got:      '{result}'")
                failed += 1

    print(f"\nGenerate filename tests: {passed} passed, {failed} failed\n")
    return failed == 0


def test_url_encoding():
    """Test URL encoding for Chinese filenames"""
    _run_url_encoding_cases()


def _run_url_encoding_cases():
    """实际断言 URL 编码行为（__main__ 脚本入口需要 bool 算退出码）"""
    from urllib.parse import quote, unquote

    test_cases = [
        "深度学习入门-校对文本-哔哩哔哩.txt",
        "Python Tutorial-总结文本-YouTube.txt",
        "Mixed 中英文 Title-校对文本-哔哩哔哩.txt",
    ]

    for filename in test_cases:
        encoded = quote(filename)
        print(f"Original: {filename}")
        print(f"Encoded:  {encoded}")
        # 编码结果必须只含 ASCII（可安全进 URL），且能无损还原
        assert encoded.isascii(), f"编码结果含非 ASCII 字符: {encoded}"
        assert unquote(encoded) == filename, f"编码不可逆: {encoded}"
        # 空格必须被转义，空格原样出现会截断 URL
        assert " " not in encoded, f"编码结果未转义空格: {encoded}"
        print()

    return True


def test_interrupted_raw_export_returns_body(tmp_path):
    """An interrupted task's captured transcript exports like success."""
    from src.video_transcript_api.api.routes.views import handle_raw_export
    from src.video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
    from src.video_transcript_api.cache.cache_manager import CacheManager

    cache = CacheManager(cache_dir=str(tmp_path))
    url = "https://example.com/interrupted"
    try:
        task = cache.create_task(url, platform="bilibili", media_id="interrupted")
        cache.save_cache(
            "bilibili", url, "interrupted", False, "raw transcript body", "capswriter",
            title="Interrupted Demo",
        )
        cache.update_task_status(task["task_id"], "failed", platform="bilibili", media_id="interrupted")
        view_data = ViewTokenResolver(cache).get_view_data_by_token(task["view_token"])
        assert view_data["status"] == "interrupted"
    finally:
        cache.close()
    response = handle_raw_export(view_data, "transcript")
    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "raw transcript body" in body


if __name__ == "__main__":
    print("=" * 60)
    print("Raw Export Functionality Tests")
    print("=" * 60)
    print()

    results = []

    # Run all tests
    results.append(("Sanitize Filename", _run_sanitize_filename_cases()))
    results.append(("Generate Download Filename", _run_generate_download_filename_cases()))
    results.append(("URL Encoding", _run_url_encoding_cases()))

    # Summary
    print("=" * 60)
    print("Test Summary")
    print("=" * 60)

    all_passed = True
    for test_name, passed in results:
        status = "[PASSED]" if passed else "[FAILED]"
        print(f"{test_name}: {status}")
        if not passed:
            all_passed = False

    print()
    if all_passed:
        print("All tests passed!")
        sys.exit(0)
    else:
        print("Some tests failed!")
        sys.exit(1)
