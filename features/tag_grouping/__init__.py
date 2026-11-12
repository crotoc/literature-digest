"""features/tag_grouping。详见 contract.py。"""

from features.tag_grouping.contract import (
    JOB_KIND_MERGE,
    MAX_CLUSTER_SIZE,
    MAX_GROUP_SIZE,
    MIN_POOL_FOR_GROUPING,
    MergeResult,
    TagClusterProposal,
    TagGroupingError,
    apply_tag_groups,
    merge_tags,
    propose_ai_duplicates,
    propose_ai_groups,
)

__all__ = [
    "JOB_KIND_MERGE",
    "MAX_CLUSTER_SIZE",
    "MAX_GROUP_SIZE",
    "MIN_POOL_FOR_GROUPING",
    "MergeResult",
    "TagClusterProposal",
    "TagGroupingError",
    "apply_tag_groups",
    "merge_tags",
    "propose_ai_duplicates",
    "propose_ai_groups",
]
