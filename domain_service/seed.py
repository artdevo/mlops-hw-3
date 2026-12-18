"""python -m domain_service.seed [--ns prod]: идемпотентная загрузка data/service_state.json.
Созданные через API обращения не удаляются и не дублируются."""
import argparse
import json

from . import config
from .core import DomainStore

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--ns", default="prod")
    args = p.parse_args()
    store = DomainStore(config.db_path(), config.data_dir() / "service_state.json")
    print("domain seed:", json.dumps(store.seed(args.ns), ensure_ascii=False))
