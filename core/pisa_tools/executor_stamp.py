"""Write the executor's suite stamp into the image (CI, after the executor's tests are green):

uv run python -m pisa_tools.executor_stamp
"""

from pisa.brain import executor_stamp


def main() -> None:
    stamp = executor_stamp.write(executor_stamp.worker_binary())
    print(f"executor stamp written: monty {stamp.monty_version}, suite {stamp.suite_version}")


if __name__ == "__main__":
    main()
