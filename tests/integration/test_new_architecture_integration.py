"""Test new architecture integration"""

from unittest.mock import Mock as _UsageRecorderMock

import sys
from pathlib import Path

# Add project root to Python path
project_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(project_root / "src"))


def test_coordinator_initialization():
    """Test coordinator initialization"""
    assert _run_coordinator_init_cases()


def _run_coordinator_init_cases():
    """Construct a coordinator and verify that configuration reaches it."""
    print("\nTesting coordinator initialization...")

    try:
        from video_transcript_api.llm import LLMCoordinator
        from video_transcript_api.utils.logging import load_config

        config = load_config()
        cache_dir = config.get("storage", {}).get("cache_dir", "./data/cache")

        coordinator = LLMCoordinator(
            config_dict=config,
            cache_dir=cache_dir,
            media_cache_manager=object(),
            usage_recorder=_UsageRecorderMock(),
        )
        # 真断言：配置字段真的到位，而不是「构造过程恰好没抛异常」
        assert coordinator.config is not None, "coordinator.config 为空"
        assert coordinator.config.calibrate_model, "calibrate_model 未从配置读入"
        print("[PASS] Coordinator initialized successfully")
        print(f"   - Cache dir: {cache_dir}")
        print(f"   - Calibrate model: {coordinator.config.calibrate_model}")

        return coordinator
    except Exception as e:
        print(f"[FAIL] Coordinator initialization failed: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_process_interface(bound_test_runtime):
    """The coordinator exposed by a running runtime supports processing."""
    from video_transcript_api.api.context import get_llm_coordinator

    bound_test_runtime.start()
    try:
        assert _run_process_interface_cases(get_llm_coordinator())
    finally:
        bound_test_runtime.close()


def _run_process_interface_cases(coordinator):
    """Check that the coordinator provides a callable process method."""
    print("\nTesting process interface...")

    try:
        # Check if interface exists
        assert hasattr(coordinator, 'process'), "Missing process method"
        assert callable(coordinator.process), "process 不可调用"

        print("[PASS] process interface exists")
        print("   - Method signature check passed")

        return True
    except Exception as e:
        print(f"[FAIL] process interface test failed: {e}")
        import traceback
        traceback.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print("New Architecture Integration Test")
    print("=" * 60)

    results = []

    coordinator = _run_coordinator_init_cases()
    results.append(("Coordinator Init", bool(coordinator)))
    results.append(("Interface Test", _run_process_interface_cases(coordinator)))

    print("\n" + "=" * 60)
    print("Test Summary")
    print("=" * 60)

    for name, passed in results:
        status = "[PASS]" if passed else "[FAIL]"
        print(f"{name}: {status}")

    all_passed = all(passed for _, passed in results)

    if all_passed:
        print("\nAll tests passed! New architecture integration successful.")
        sys.exit(0)
    else:
        print("\nSome tests failed. Please check error messages.")
        sys.exit(1)