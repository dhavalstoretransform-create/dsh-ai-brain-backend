# Evaluation tests

Reserved for RAG and agent quality evaluations (retrieval recall, groundedness, answer
correctness, prompt-injection resistance) once those features exist. These run separately
from unit/integration tests because they may call real models: `pytest tests/evaluation -m evaluation`.

Stage 3.8.6 retrieval evaluation is not a pytest suite: it runs on a dataset with
`python -m scripts.evaluate_retrieval` (see docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md).
Its own code is tested in `tests/unit/test_evaluation_*.py` and
`tests/integration/test_evaluation_runner.py`.
