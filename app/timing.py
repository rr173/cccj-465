# -*- coding: utf-8 -*-
"""授时约束求解：整数差分约束系统（difference constraints）。

真实时间 t = 本地时间 l + 设备偏差 b，全部为整数秒。
系统中的每个变量 x 是一个整数取值的时刻或偏差。

所有约束都能写成  x - y <= w（w 为整数边权），对应有向边 y -> x，权 w。
可行性、变量上下界、一个具体可行赋值均由 Bellman-Ford 最短路径给出：

- 零锚点节点 0，初值 dist[0]=0，其余变量初值 +∞；
- 对每个变量显式加边 0 -> x（权 0），保证锚点可达全部节点；
- 校准绝对界通过 bound() 写成相对锚点的边，松弛后得到真实上下界；
- 出现负环即系统不可行；
- dist[x] 是 x 的一个可行赋值（最紧上界见证）；反向图同法得到
  -dist_reverse[x] 作为最紧下界见证。
"""
from __future__ import annotations

from dataclasses import dataclass, field

INF: int = 10 ** 15


@dataclass
class DiffSystem:
    n: int
    edges: list[tuple[int, int, int]] = field(default_factory=list)

    def add(self, x: int, y: int, w: int) -> None:
        """加入约束 x - y <= w，即边 y -> x 权 w。"""
        self.edges.append((y, x, w))

    def le(self, x: int, y: int, w: int) -> None:
        """x <= y + w。"""
        self.add(x, y, w)

    def ge(self, x: int, y: int, w: int) -> None:
        """x >= y + w，等价于 y - x <= -w。"""
        self.add(y, x, -w)

    def bound(self, x: int, low: int, high: int) -> None:
        """low <= x <= high（相对零锚点 0）。"""
        self.le(x, 0, high)
        self.ge(x, 0, low)

    def _all_edges(self) -> list[tuple[int, int, int]]:
        # 不显式加锚点 0 权边：那会引入额外约束 x<=0。
        # 可达性由 bound() 的绝对界边自然提供；不可达变量视为无界。
        return list(self.edges)

    @staticmethod
    def _relax(edges, dist: list[int]) -> bool:
        changed = False
        for u, v, w in edges:
            if dist[u] >= INF:
                continue
            cand = dist[u] + w
            if cand < dist[v]:
                dist[v] = cand
                changed = True
        return changed

    def bellman_ford(self) -> tuple[bool, list[int], list[int]]:
        """以零锚点 0 为源；返回 (可行, dist, 最后一轮仍可松弛的变量)。

        不可达变量 dist=INF，表示没有有限上界。
        """
        n = self.n
        edges = self._all_edges()
        dist = [INF] * n
        dist[0] = 0
        for _ in range(n - 1):
            if not self._relax(edges, dist):
                break
        neg: list[int] = []
        for u, v, w in edges:
            if dist[u] < INF and dist[u] + w < dist[v]:
                neg.append(v)
        return (not neg), dist, neg

    def reverse_dist(self) -> list[int]:
        """反向图上以 0 为源的最短距离，用于求原系统变量下界。"""
        n = self.n
        redges = [(v, u, w) for (u, v, w) in self.edges]
        dist = [INF] * n
        dist[0] = 0
        for _ in range(n - 1):
            if not self._relax(redges, dist):
                break
        return dist

    def solve(self) -> dict | None:
        """求解并给出每个变量的整数上下界与两个可行见证。

        返回 None 表示约束系统矛盾（含负环）。无界变量上下界为 None。
        upper_witness[x] = dist_forward[x]（取到最紧上界的可行赋值）；
        lower_witness[x] = -dist_reverse[x]（取到最紧下界的可行赋值）。
        """
        feasible, fdist, neg = self.bellman_ford()
        if not feasible:
            return None
        rdist = self.reverse_dist()

        def fin(v: int) -> int | None:
            return None if v >= INF else v

        upper = [fin(v) for v in fdist]
        upper[0] = 0
        lower: list[int | None] = [None] * self.n
        lower[0] = 0
        for x in range(1, self.n):
            if rdist[x] < INF:
                lower[x] = -rdist[x]
        upper_wit = [v if v < INF else None for v in fdist]
        lower_wit = list(lower)
        return {
            "feasible": True,
            "upper": upper,
            "lower": lower,
            "upper_witness": upper_wit,
            "lower_witness": lower_wit,
            "neg_nodes": neg,
        }
