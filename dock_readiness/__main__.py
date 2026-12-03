"""Run the offline freight terminal demonstrations."""

import argparse
import json

from .demo import demo
from .early_demo import early_demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['demo', 'early-demo'])
    args = parser.parse_args()
    if args.action == 'demo':
        result = demo()
    else:
        result = early_demo()
    print(json.dumps(result, default=str, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
