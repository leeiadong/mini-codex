from mini_codex.model.client import ModelClient
from mini_codex.model.messages import Message
from mini_codex.tools.registry import ToolRegistry
from mini_codex.tools.executor import ToolExecutor
from mini_codex.context.manager import ContextManager
from mini_codex.context.summary import ContextSummary
from mini_codex.storage.store import SessionStore
from mini_codex.storage.session import Session

import logging
from datetime import datetime

logger = logging.getLogger(__name__)


class Agent:

    def __init__(
        self,
        model: ModelClient,
        tools: ToolRegistry,
        max_steps: int = 10,
        context_manager: ContextManager | None = None,
        session_store: SessionStore | None = None,
    ):
        self.model = model
        self.tools = tools
        self.max_steps = max_steps
        self.tool_executor = ToolExecutor(tools)
        self.context_manager = context_manager
        self.session_store = session_store

    def _restore_session(
        self,
        session: Session,
        messages: list[Message],
        summary: ContextSummary | None,
        updated_at: datetime,
    ) -> None:
        session.messages[:] = messages
        session.summary = summary
        session.updated_at = updated_at

        try:
            self.session_store.save(session)
        except Exception:
            logger.exception(
                "Failed to roll back session %s",
                session.session_id,
            )

    def create_session(self) -> str:
        if self.session_store is None:
            raise RuntimeError(
                "SessionStore is not configured"
            )

        session = Session()
        self.session_store.save(session)

        return session.session_id

    def run(self, user_input: str, session_id: str | None = None) -> str:
        session = None
        original_messages = None
        original_summary = None
        original_updated_at = None

        try:
            # 1. 初始化消息
            if self.session_store is not None:
                if session_id is None:
                    raise ValueError(
                        "session_id is required when SessionStore is configured"
                    )

                session = self.session_store.get(session_id)

                if session is None:
                    raise ValueError(
                        f"Session does not exist: {session_id}"
                    )

                original_messages = list(session.messages)
                original_summary = session.summary
                original_updated_at = session.updated_at
                messages = session.messages

                session.add_message(
                    Message(role="user", content=user_input)
                )

                self.session_store.save(session)

            else:
                messages = [Message(role="user", content=user_input)]

            return self._run_loop(messages, session)
        except BaseException:
            if (
                session is not None
                and original_messages is not None
                and original_updated_at is not None
            ):
                self._restore_session(
                    session=session,
                    messages=original_messages,
                    summary=original_summary,
                    updated_at=original_updated_at,
                )

            raise

    def _run_loop(
        self,
        messages: list[Message],
        session: Session | None,
    ) -> str:
        for step in range(self.max_steps):

            logger.info(
                "Step %d/%d: Calling model",
                step + 1,
                self.max_steps,
            )

            # 3. 调用模型
            tool_schemas = self.tools.get_schemas()
            if self.context_manager is not None:
                prepared_context = self.context_manager.prepare(
                    messages=messages,
                    tools=tool_schemas,
                    previous_summary=(
                        session.summary if session is not None else None
                    ),
                )
                prepared_messages = prepared_context.messages
                if session is not None and prepared_context.summary != session.summary:
                    session.set_summary(prepared_context.summary)
                    self.session_store.save(session)
            else:
                prepared_messages = messages

            response = self.model.complete(
                prepared_messages,
                tools=tool_schemas,
            )

            logger.info(
                "Model returned %d tool call(s)",
                len(response.tool_calls),
            )

            # 4. 构造 Assistant Message
            assistant_message = Message(
                role="assistant",
                content=response.content,
                tool_calls=response.tool_calls,
            )

            # 5. 没有 Tool Calls，任务完成
            if not response.tool_calls:
                messages.append(assistant_message)

                if session is not None:
                    session.touch()
                    self.session_store.save(session)

                logger.info("Agent task completed")
                return response.content or ""

            # 6. 执行所有 Tool Calls
            tool_messages = []

            for tool_call in response.tool_calls:

                logger.info(
                    "Executing tool: %s (call_id=%s)",
                    tool_call.name,
                    tool_call.id,
                )

                result = self.tool_executor.execute(tool_call)

                logger.info(
                    "Tool finished: name=%s, success=%s, exit_code=%s, output_chars=%d",
                    result.tool_name,
                    result.success,
                    result.exit_code,
                    len(result.output),
                )

                tool_messages.append(
                    Message(
                        role="tool",
                        content=result.to_message_content(),
                        tool_call_id=tool_call.id,
                    )
                )

            # 7. 完成全部 Tool Calls 后，一起追加
            messages.append(assistant_message)
            messages.extend(tool_messages)

            # 8. 持久化完整消息组
            if session is not None:
                session.touch()
                self.session_store.save(session)

        # 9. 超过最大执行步数
        raise RuntimeError(
            f"Agent exceeded maximum steps: {self.max_steps}"
        )
