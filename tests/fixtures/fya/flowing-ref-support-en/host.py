"""Drive the support Agent from an ordinary Python program."""

import asyncio
import json
from pathlib import Path

from flowing import launch


async def run():
    runtime = await launch(str(Path(__file__).resolve().parent))
    try:
        agent = await runtime.get_agent("ticket-42", strict=True)
        agent.set_live_preview(False)
        result = await agent.query("Can an unopened item bought 12 days ago be returned?")
        if result.status != "completed":
            raise RuntimeError(f"Ticket processing ended with {result.status}")
        draft = json.loads(result.final_text)
        print(json.dumps(draft, ensure_ascii=False, indent=2))
        print(f"Search attempts: {agent.state.search_count}")
        print(f"Completed searches: {agent.state.completed_searches}")
        print(f"Application events: {runtime.get_resource('activity').searches}")
    finally:
        await runtime.shutdown()


if __name__ == "__main__":
    asyncio.run(run())
