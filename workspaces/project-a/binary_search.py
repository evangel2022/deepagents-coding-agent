"""简单的二分查找（迭代版）。"""

from typing import List, Optional


def binary_search(nums: List[int], target: int) -> Optional[int]:
    """在升序列表 nums 中查找 target。

    找到则返回下标，找不到返回 None。

    >>> binary_search([1, 3, 5, 7, 9], 7)
    3
    >>> binary_search([1, 3, 5, 7, 9], 4) is None
    True
    """
    left, right = 0, len(nums) - 1

    while left <= right:
        mid = (left + right) // 2
        if nums[mid] == target:
            return mid
        if nums[mid] < target:
            left = mid + 1
        else:
            right = mid - 1

    return None


if __name__ == "__main__":
    data = [1, 3, 5, 7, 9, 11]
    for target in (7, 4):
        print(f"查找 {target}: 下标 = {binary_search(data, target)}")
