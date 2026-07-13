from setuptools import setup

setup(
    name="graindrop",
    version="0.1.0",
    description="Audio capture pipeline — transcribe voice memos and serve audio+transcript via MCP",
    py_modules=["graindrop_mcp", "graindrop_watcher"],
    python_requires=">=3.10",
    install_requires=["mcp>=1.0.0"],
    license="MIT",
    url="https://github.com/stuartmhannon/graindrop",
)
