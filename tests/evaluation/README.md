# Evaluation tests

Reserved for RAG and agent quality evaluations (retrieval recall, groundedness, answer
correctness, prompt-injection resistance) once those features exist. These run separately
from unit/integration tests because they may call real models: `pytest tests/evaluation -m evaluation`.
