"""最小冒烟测试：验证包能被导入、版本号存在。

真正的测试从 M0（假模型服务器）开始写。
"""

import meteor


def test_package_imports() -> None:
    assert isinstance(meteor.__version__, str)
    assert meteor.__version__
