# Where the files of the reproduce check come from

`w30_b80_coco150.json` lists every file with its checksum and address. `scripts/reproduce_number.py` reads it.

| File | What it is | Terms |
|---|---|---|
| `yolo26n.pt` | Stock YOLO26n, downloaded from Ultralytics | AGPL-3.0 |
| `w30_b80.pt` | The hardened model: 80% of a YOLO26n fine-tuned against patches, 20% stock | AGPL-3.0, like the model it is made from |
| `r3_20k.png` | The original patch, trained against stock YOLO26n. **Started from TC-EGA's patch** | AGPL-3.0, with the notice below |
| `ka1_r3_s15000.png` | The strongest of the 12 patches tried on `w30_b80`. Trained against it, starting from `r3_20k` | AGPL-3.0, with the notice below |
| 150 photos | COCO val2017. Not included: each has its own Flickr license, and most may not be passed on changed or used commercially. The script downloads them from COCO | Each photo's own |
| 562 person boxes, in the JSON file | COCO 2017 annotations, by the COCO Consortium. Changed: only the people in these 150 photos, crowd boxes left out, rewritten as shares of the photo | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |

**These are digital research patches** for testing detectors you own or may test. Neither was ever printed.

## TC-EGA

Hu et al., "Adversarial Texture for Fooling Person Detectors in the Physical World", CVPR 2022, [code](https://github.com/WhoTHU/Adversarial_Texture). The starting picture is the YOLOv5 version from the [APDE](https://github.com/Gandolfczjh/APDE) collection, which its README marks as MIT. Both patches still resemble it. TC-EGA's notice:

```
MIT License

Copyright (c) 2022 Zhanhao Hu

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
