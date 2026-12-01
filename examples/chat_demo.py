from ops_copilot.llm.client import UnifiedLLMClient


def main() -> None:
    response = UnifiedLLMClient().chat(
        [
            {
                "role": "user",
                "content": "服务发布后出现 CrashLoopBackOff，应先收集哪些信息？",
            }
        ],
        stream=True,
    )
    print(response.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
