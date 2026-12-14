import asyncio
from typing import Dict, Any, List

from ...websocket.manager import ws_manager
from ..judge import evaluate_single_dabba
from ...models.pydantic_models import TopicCluster, JudgeVerdict, ReconciliationState


# node 4 - run judge on each disjoint topic bucket and stream verdicts
async def llm_judge_node(state: ReconciliationState) -> Dict[str, Any]:
    thread_id = state.get("thread_id")
    if state.get("error"):
        return {"verdicts": []}

    raw_clusters = state.get("clusters", [])
    if not raw_clusters:
        return {"verdicts": []}

    clusters = [TopicCluster(**c) for c in raw_clusters]

    if thread_id:
        await ws_manager.broadcast(thread_id, "STAGE_CHANGED", {
            "stage": "LLM_JUDGE",
            "message": f"Evaluating {len(clusters)} topic buckets with AI Judge..."
        })

    semaphore = asyncio.Semaphore(5)

    async def evaluate_and_stream(c: TopicCluster) -> List[JudgeVerdict]:
        cluster_verdicts = await evaluate_single_dabba(c, semaphore)
        if not cluster_verdicts:
            return []
        if isinstance(cluster_verdicts, JudgeVerdict):
            cluster_verdicts = [cluster_verdicts]

        if thread_id:
            for verdict in cluster_verdicts:
                await ws_manager.broadcast(thread_id, "VERDICT_STREAM", {
                    "dabba_id": c.dabba_id,
                    "verdict": verdict.model_dump()
                })
        return cluster_verdicts

    try:
        per_cluster = await asyncio.gather(*[evaluate_and_stream(c) for c in clusters], return_exceptions=True)
        verdicts: List[JudgeVerdict] = []
        for item in per_cluster:
            if isinstance(item, list):
                verdicts.extend(item)
        return {
            "verdicts": [v.model_dump() for v in verdicts]
        }
    except Exception as e:
        error_msg = f"Judge error: {str(e)}"
        if thread_id:
            await ws_manager.broadcast(thread_id, "PIPELINE_ERROR", {"message": error_msg})
        return {
            "verdicts": [],
            "error": error_msg
        }
