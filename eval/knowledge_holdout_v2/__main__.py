"""python -m eval.knowledge_holdout_v2 run DIRECTORY | score DIRECTORY"""

from loguru import logger

from eval.knowledge_holdout import __main__ as runner
from . import IDS, MANIFEST_SHA256, load_cases, load_questions


def main(argv=None):
    suite = runner.Suite("knowledge_holdout_v2", MANIFEST_SHA256, IDS, load_questions, load_cases)
    runner.main(argv, suite=suite)


if __name__ == "__main__":
    logger.remove()
    main()
