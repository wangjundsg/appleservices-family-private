# CAPTCHA GPU 训练交接（2026-11-30）

## 已知结论

- 当前最佳实验模型是 `best-v1`：独立真实清晰集 135/183（73.8%），CER 7.06%，CPU 约 20.6 ms/张，导出模型约 20.5 MiB。
- 现用通用模型：84/183（45.9%），CER 19.12%。生产模型未替换。
- Hansda 公开预训练再做真实微调出现负迁移：72/183（39.3%），CER 19.85%。公开检查点仅为复现实验，默认不要作为新训练起点。
- 149 张不可读图片不属于 OCR 字符训练；最终独立验收集不随训练包发送。

## 交接包内容

- `data/real-clear`：782/30/20 张真实清晰训练、验证、测试分组。
- `data/public-prepared`：10,000/2,000 张公开 train/test，仅供复现实验。
- `models/official-small/pretrained.pdparams`：官方 small 预训练权重。
- `models/best-v1`：当前最佳实验模型的训练权重、导出推理模型和评估摘要。
- `models/public-pretrained`：公开集预训练检查点，仅供复现负迁移。
- `source`：本任务训练/评估脚本及固定 PaddleOCR 训练源码。
- `reports`：数据清单、训练摘要和独立评估 JSON。
- `SHA256SUMS.txt`：包内文件校验值。

包内不含账户状态、密钥、日志、149 张不可读图片或 200 张独立验收图片。

## 台式机环境

在 SSD 上解压。创建新的 Python 虚拟环境，不复制原电脑的 `.tools/ocr-training`。根据台式机 NVIDIA 驱动，按 PaddlePaddle 官方安装说明选择兼容的 GPU wheel，并安装 `source/PaddleOCR-training/requirements.txt` 中的依赖。

先验证 GPU：

```powershell
python -c "import paddle; print(paddle.__version__, paddle.is_compiled_with_cuda(), paddle.device.get_device())"
```

必须看到 `True`。训练日志必须显示 `device Place(gpu:0)`，否则立即停止检查环境。

## 现有数据 GPU 冒烟训练

```powershell
python source/tools/captcha/train_local.py `
  --dataset data/real-clear `
  --source source/PaddleOCR-training `
  --pretrained models/official-small/pretrained.pdparams `
  --out runs/real-small-gpu-smoke `
  --epochs 1 --batch-size 8 --cpu-threads 2 --learning-rate 0.00005 --device gpu `
  --train-labels human-train.csv `
  --validation-labels human-validation.csv `
  --test-labels human-test.csv
```

GTX 1660 SUPER 只有 6 GB 显存，先从批大小 8 开始；显存不足降到 4，稳定后再尝试提高。不要以公开 test 代替真实验证集。

## 3000 张真实数据到齐后

保留独立验收集不动，将新的人工作真值按来源和难度分为训练、验证、内部测试。看不清图片不赋字符标签、不进入 OCR。建议至少比较：

1. 官方 small 预训练 → 全部真实清晰训练集。
2. 当前 `best-v1/latest.pdparams` → 新增真实清晰训练集。
3. 官方 medium 预训练 → 全部真实清晰训练集。

medium 使用：

```powershell
python source/tools/captcha/train_local.py `
  --model-config configs/rec/PP-OCRv6/PP-OCRv6_medium_rec.yml `
  --pretrained <与-medium-结构匹配的官方预训练权重> `
  --device gpu <其余参数与上例相同>
```

不得把 small 权重加载到 medium。训练结束只把候选导出模型和摘要带回原电脑，由封存独立集比较整串准确率、CER、耗时和模型大小；合格前不替换生产模型。
