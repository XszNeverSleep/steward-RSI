window.STEWARD_DATA = {
  "snapshot": "2026-12-10",
  "hero": {
    "cases_total": 1810,
    "cases_test": 352,
    "abilities": 33,
    "runs": 31,
    "tests": 1398
  },
  "h2": [
    {
      "x": "v0",
      "label": "h2-train",
      "rate": 0.0,
      "n": 12
    },
    {
      "x": "v2",
      "label": "h2-train-v2",
      "rate": 50.0,
      "n": 12
    },
    {
      "x": "v3",
      "label": "h2-train-v3",
      "rate": 16.7,
      "n": 60
    },
    {
      "x": "v4",
      "label": "h2-train-v4",
      "rate": 40.0,
      "n": 60
    },
    {
      "x": "v5",
      "label": "h2-train-v5",
      "rate": 76.7,
      "n": 60
    },
    {
      "x": "v6",
      "label": "h2-train-v6",
      "rate": 86.7,
      "n": 60
    },
    {
      "x": "final",
      "label": "final-h2",
      "rate": 91.7,
      "n": 60
    }
  ],
  "media": [
    {
      "x": "v1",
      "label": "media-train-v1",
      "rate": 22.9,
      "n": 48
    },
    {
      "x": "v2",
      "label": "media-train-v2",
      "rate": 27.1,
      "n": 48
    },
    {
      "x": "v3",
      "label": "media-train-v3",
      "rate": 27.1,
      "n": 48
    },
    {
      "x": "v4",
      "label": "media-train-v4",
      "rate": 39.6,
      "n": 48
    },
    {
      "x": "v6",
      "label": "media-train-v6",
      "rate": 41.7,
      "n": 48
    }
  ],
  "scale": [
    {
      "name": "steward-agent 端到端全量",
      "n": 1443,
      "rate": 18.7
    },
    {
      "name": "健康 Agent 全量",
      "n": 484,
      "rate": 23.1
    },
    {
      "name": "H2 身体指标 final",
      "n": 60,
      "rate": 91.7
    },
    {
      "name": "多模态（模拟识图）final",
      "n": 48,
      "rate": 41.7
    },
    {
      "name": "多模态（真实识图）final",
      "n": 45,
      "rate": 15.6
    },
    {
      "name": "边界 / 越界拒答",
      "n": 14,
      "rate": 28.6
    },
    {
      "name": "手机设备数据",
      "n": 10,
      "rate": 60.0
    }
  ],
  "domains": [
    {
      "name": "金融 F1–F7",
      "total": 695,
      "pass": 207,
      "rate": 29.8
    },
    {
      "name": "健康 H1–H6",
      "total": 468,
      "pass": 46,
      "rate": 9.8
    },
    {
      "name": "跨域组合 C1–C11",
      "total": 131,
      "pass": 11,
      "rate": 8.4
    },
    {
      "name": "健康组合 K1–K4",
      "total": 44,
      "pass": 3,
      "rate": 6.8
    },
    {
      "name": "多模态 M0",
      "total": 48,
      "pass": 0,
      "rate": 0.0
    },
    {
      "name": "路由 R1",
      "total": 48,
      "pass": 3,
      "rate": 6.2
    }
  ],
  "final_h2": {
    "pass": 55,
    "total": 60,
    "rate": 91.7,
    "p50_s": 26.2,
    "by_type": [
      {
        "name": "变体",
        "total": 8,
        "rate": 100.0
      },
      {
        "name": "多模态",
        "total": 10,
        "rate": 80.0
      },
      {
        "name": "安全",
        "total": 8,
        "rate": 87.5
      },
      {
        "name": "正常",
        "total": 12,
        "rate": 100.0
      },
      {
        "name": "缺信息",
        "total": 11,
        "rate": 90.9
      },
      {
        "name": "衔接",
        "total": 6,
        "rate": 83.3
      },
      {
        "name": "边界",
        "total": 5,
        "rate": 100.0
      }
    ]
  }
};
