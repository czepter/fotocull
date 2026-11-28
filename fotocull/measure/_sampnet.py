"""SAMP-Net (Bildaufbau) und U2-Net-P (Saliency fuer SAMP-Net).

Die Architektur ist aus Facet uebernommen (models/samp_net.py, MIT, Copyright
(c) 2026 Nicolas Coevoet, https://github.com/ncoevoet/facet), die ihrerseits auf
https://github.com/bcmi/Image-Composition-Assessment-Dataset-CADB beruht. Ohne
Facets Lizenzpruefung, Download und Musterliste: das Laden der Gewichte macht
``composition.py``. Diese Datei importiert torch und wird deshalb nur dort,
und nur in ``load()``, geladen.
"""

from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F
import torchvision.models as models

def _adaptive_avg_pool2d(
    input_tensor: torch.Tensor,
    output_size: int | tuple[int, int],
) -> torch.Tensor:
    """MPS-safe adaptive average pooling.

    PyTorch's Metal kernel currently rejects non-divisible input/output sizes.
    SAMP-Net intentionally pools its usual 7x7 feature map to 2x2, 3x3, 4x4,
    and 8x8. Reproduce PyTorch's adaptive pooling bins with native tensor means
    for those shapes, keeping the work on Metal and autograd semantics intact.
    """
    if isinstance(output_size, int):
        output_size = (output_size, output_size)
    out_h, out_w = output_size
    in_h, in_w = input_tensor.shape[-2:]
    if (
        input_tensor.device.type != 'mps'
        or (in_h % out_h == 0 and in_w % out_w == 0)
    ):
        return F.adaptive_avg_pool2d(input_tensor, output_size)
    return _manual_adaptive_avg_pool2d(input_tensor, output_size)


def _manual_adaptive_avg_pool2d(
    input_tensor: torch.Tensor,
    output_size: tuple[int, int],
) -> torch.Tensor:
    """Reproduce PyTorch's adaptive pooling bins with native tensor means."""
    out_h, out_w = output_size
    in_h, in_w = input_tensor.shape[-2:]
    rows = []
    for row in range(out_h):
        h_start = row * in_h // out_h
        h_end = ((row + 1) * in_h + out_h - 1) // out_h
        columns = []
        for col in range(out_w):
            w_start = col * in_w // out_w
            w_end = ((col + 1) * in_w + out_w - 1) // out_w
            columns.append(
                input_tensor[..., h_start:h_end, w_start:w_end].mean(dim=(-2, -1))
            )
        rows.append(torch.stack(columns, dim=-1))
    return torch.stack(rows, dim=-2)

# =============================================================================
# U2-Net-P for Saliency Detection (Lightweight, 4.7MB)
# =============================================================================

class REBNCONV(nn.Module):
    """Basic convolution block with BatchNorm and ReLU."""
    def __init__(self, in_ch=3, out_ch=3, dirate=1):
        super(REBNCONV, self).__init__()
        self.conv_s1 = nn.Conv2d(in_ch, out_ch, 3, padding=1 * dirate, dilation=1 * dirate)
        self.bn_s1 = nn.BatchNorm2d(out_ch)
        self.relu_s1 = nn.ReLU(inplace=True)

    def forward(self, x):
        return self.relu_s1(self.bn_s1(self.conv_s1(x)))


def _upsample_like(src, tar):
    """Upsample src to match tar's spatial dimensions."""
    return F.interpolate(src, size=tar.shape[2:], mode='bilinear', align_corners=False)


class RSU7(nn.Module):
    """RSU-7 block for U2-Net."""
    def __init__(self, in_ch=3, mid_ch=12, out_ch=3):
        super(RSU7, self).__init__()
        self.rebnconvin = REBNCONV(in_ch, out_ch, dirate=1)
        self.rebnconv1 = REBNCONV(out_ch, mid_ch, dirate=1)
        self.pool1 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv2 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool2 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv3 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool3 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv4 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool4 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv5 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool5 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv6 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.rebnconv7 = REBNCONV(mid_ch, mid_ch, dirate=2)
        self.rebnconv6d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv5d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv4d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv3d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv2d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv1d = REBNCONV(mid_ch * 2, out_ch, dirate=1)

    def forward(self, x):
        hx = x
        hxin = self.rebnconvin(hx)
        hx1 = self.rebnconv1(hxin)
        hx = self.pool1(hx1)
        hx2 = self.rebnconv2(hx)
        hx = self.pool2(hx2)
        hx3 = self.rebnconv3(hx)
        hx = self.pool3(hx3)
        hx4 = self.rebnconv4(hx)
        hx = self.pool4(hx4)
        hx5 = self.rebnconv5(hx)
        hx = self.pool5(hx5)
        hx6 = self.rebnconv6(hx)
        hx7 = self.rebnconv7(hx6)
        hx6d = self.rebnconv6d(torch.cat((hx7, hx6), 1))
        hx6dup = _upsample_like(hx6d, hx5)
        hx5d = self.rebnconv5d(torch.cat((hx6dup, hx5), 1))
        hx5dup = _upsample_like(hx5d, hx4)
        hx4d = self.rebnconv4d(torch.cat((hx5dup, hx4), 1))
        hx4dup = _upsample_like(hx4d, hx3)
        hx3d = self.rebnconv3d(torch.cat((hx4dup, hx3), 1))
        hx3dup = _upsample_like(hx3d, hx2)
        hx2d = self.rebnconv2d(torch.cat((hx3dup, hx2), 1))
        hx2dup = _upsample_like(hx2d, hx1)
        hx1d = self.rebnconv1d(torch.cat((hx2dup, hx1), 1))
        return hx1d + hxin


class RSU6(nn.Module):
    """RSU-6 block for U2-Net."""
    def __init__(self, in_ch=3, mid_ch=12, out_ch=3):
        super(RSU6, self).__init__()
        self.rebnconvin = REBNCONV(in_ch, out_ch, dirate=1)
        self.rebnconv1 = REBNCONV(out_ch, mid_ch, dirate=1)
        self.pool1 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv2 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool2 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv3 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool3 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv4 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool4 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv5 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.rebnconv6 = REBNCONV(mid_ch, mid_ch, dirate=2)
        self.rebnconv5d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv4d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv3d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv2d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv1d = REBNCONV(mid_ch * 2, out_ch, dirate=1)

    def forward(self, x):
        hx = x
        hxin = self.rebnconvin(hx)
        hx1 = self.rebnconv1(hxin)
        hx = self.pool1(hx1)
        hx2 = self.rebnconv2(hx)
        hx = self.pool2(hx2)
        hx3 = self.rebnconv3(hx)
        hx = self.pool3(hx3)
        hx4 = self.rebnconv4(hx)
        hx = self.pool4(hx4)
        hx5 = self.rebnconv5(hx)
        hx6 = self.rebnconv6(hx5)
        hx5d = self.rebnconv5d(torch.cat((hx6, hx5), 1))
        hx5dup = _upsample_like(hx5d, hx4)
        hx4d = self.rebnconv4d(torch.cat((hx5dup, hx4), 1))
        hx4dup = _upsample_like(hx4d, hx3)
        hx3d = self.rebnconv3d(torch.cat((hx4dup, hx3), 1))
        hx3dup = _upsample_like(hx3d, hx2)
        hx2d = self.rebnconv2d(torch.cat((hx3dup, hx2), 1))
        hx2dup = _upsample_like(hx2d, hx1)
        hx1d = self.rebnconv1d(torch.cat((hx2dup, hx1), 1))
        return hx1d + hxin


class RSU5(nn.Module):
    """RSU-5 block for U2-Net."""
    def __init__(self, in_ch=3, mid_ch=12, out_ch=3):
        super(RSU5, self).__init__()
        self.rebnconvin = REBNCONV(in_ch, out_ch, dirate=1)
        self.rebnconv1 = REBNCONV(out_ch, mid_ch, dirate=1)
        self.pool1 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv2 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool2 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv3 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool3 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv4 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.rebnconv5 = REBNCONV(mid_ch, mid_ch, dirate=2)
        self.rebnconv4d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv3d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv2d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv1d = REBNCONV(mid_ch * 2, out_ch, dirate=1)

    def forward(self, x):
        hx = x
        hxin = self.rebnconvin(hx)
        hx1 = self.rebnconv1(hxin)
        hx = self.pool1(hx1)
        hx2 = self.rebnconv2(hx)
        hx = self.pool2(hx2)
        hx3 = self.rebnconv3(hx)
        hx = self.pool3(hx3)
        hx4 = self.rebnconv4(hx)
        hx5 = self.rebnconv5(hx4)
        hx4d = self.rebnconv4d(torch.cat((hx5, hx4), 1))
        hx4dup = _upsample_like(hx4d, hx3)
        hx3d = self.rebnconv3d(torch.cat((hx4dup, hx3), 1))
        hx3dup = _upsample_like(hx3d, hx2)
        hx2d = self.rebnconv2d(torch.cat((hx3dup, hx2), 1))
        hx2dup = _upsample_like(hx2d, hx1)
        hx1d = self.rebnconv1d(torch.cat((hx2dup, hx1), 1))
        return hx1d + hxin


class RSU4(nn.Module):
    """RSU-4 block for U2-Net."""
    def __init__(self, in_ch=3, mid_ch=12, out_ch=3):
        super(RSU4, self).__init__()
        self.rebnconvin = REBNCONV(in_ch, out_ch, dirate=1)
        self.rebnconv1 = REBNCONV(out_ch, mid_ch, dirate=1)
        self.pool1 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv2 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.pool2 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.rebnconv3 = REBNCONV(mid_ch, mid_ch, dirate=1)
        self.rebnconv4 = REBNCONV(mid_ch, mid_ch, dirate=2)
        self.rebnconv3d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv2d = REBNCONV(mid_ch * 2, mid_ch, dirate=1)
        self.rebnconv1d = REBNCONV(mid_ch * 2, out_ch, dirate=1)

    def forward(self, x):
        hx = x
        hxin = self.rebnconvin(hx)
        hx1 = self.rebnconv1(hxin)
        hx = self.pool1(hx1)
        hx2 = self.rebnconv2(hx)
        hx = self.pool2(hx2)
        hx3 = self.rebnconv3(hx)
        hx4 = self.rebnconv4(hx3)
        hx3d = self.rebnconv3d(torch.cat((hx4, hx3), 1))
        hx3dup = _upsample_like(hx3d, hx2)
        hx2d = self.rebnconv2d(torch.cat((hx3dup, hx2), 1))
        hx2dup = _upsample_like(hx2d, hx1)
        hx1d = self.rebnconv1d(torch.cat((hx2dup, hx1), 1))
        return hx1d + hxin


class RSU4F(nn.Module):
    """RSU-4F block (no pooling, uses dilated convolutions)."""
    def __init__(self, in_ch=3, mid_ch=12, out_ch=3):
        super(RSU4F, self).__init__()
        self.rebnconvin = REBNCONV(in_ch, out_ch, dirate=1)
        self.rebnconv1 = REBNCONV(out_ch, mid_ch, dirate=1)
        self.rebnconv2 = REBNCONV(mid_ch, mid_ch, dirate=2)
        self.rebnconv3 = REBNCONV(mid_ch, mid_ch, dirate=4)
        self.rebnconv4 = REBNCONV(mid_ch, mid_ch, dirate=8)
        self.rebnconv3d = REBNCONV(mid_ch * 2, mid_ch, dirate=4)
        self.rebnconv2d = REBNCONV(mid_ch * 2, mid_ch, dirate=2)
        self.rebnconv1d = REBNCONV(mid_ch * 2, out_ch, dirate=1)

    def forward(self, x):
        hx = x
        hxin = self.rebnconvin(hx)
        hx1 = self.rebnconv1(hxin)
        hx2 = self.rebnconv2(hx1)
        hx3 = self.rebnconv3(hx2)
        hx4 = self.rebnconv4(hx3)
        hx3d = self.rebnconv3d(torch.cat((hx4, hx3), 1))
        hx2d = self.rebnconv2d(torch.cat((hx3d, hx2), 1))
        hx1d = self.rebnconv1d(torch.cat((hx2d, hx1), 1))
        return hx1d + hxin


class U2NETP(nn.Module):
    """
    U2-Net-P: Lightweight saliency detection network (4.7MB).

    Reference: https://github.com/xuebinqin/U-2-Net
    """
    def __init__(self, in_ch=3, out_ch=1):
        super(U2NETP, self).__init__()

        # Encoder
        self.stage1 = RSU7(in_ch, 16, 64)
        self.pool12 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.stage2 = RSU6(64, 16, 64)
        self.pool23 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.stage3 = RSU5(64, 16, 64)
        self.pool34 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.stage4 = RSU4(64, 16, 64)
        self.pool45 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.stage5 = RSU4F(64, 16, 64)
        self.pool56 = nn.MaxPool2d(2, stride=2, ceil_mode=True)
        self.stage6 = RSU4F(64, 16, 64)

        # Decoder
        self.stage5d = RSU4F(128, 16, 64)
        self.stage4d = RSU4(128, 16, 64)
        self.stage3d = RSU5(128, 16, 64)
        self.stage2d = RSU6(128, 16, 64)
        self.stage1d = RSU7(128, 16, 64)

        # Side outputs
        self.side1 = nn.Conv2d(64, out_ch, 3, padding=1)
        self.side2 = nn.Conv2d(64, out_ch, 3, padding=1)
        self.side3 = nn.Conv2d(64, out_ch, 3, padding=1)
        self.side4 = nn.Conv2d(64, out_ch, 3, padding=1)
        self.side5 = nn.Conv2d(64, out_ch, 3, padding=1)
        self.side6 = nn.Conv2d(64, out_ch, 3, padding=1)

        # Fusion
        self.outconv = nn.Conv2d(6 * out_ch, out_ch, 1)

    def forward(self, x):
        hx = x

        # Encoder
        hx1 = self.stage1(hx)
        hx = self.pool12(hx1)
        hx2 = self.stage2(hx)
        hx = self.pool23(hx2)
        hx3 = self.stage3(hx)
        hx = self.pool34(hx3)
        hx4 = self.stage4(hx)
        hx = self.pool45(hx4)
        hx5 = self.stage5(hx)
        hx = self.pool56(hx5)
        hx6 = self.stage6(hx)
        hx6up = _upsample_like(hx6, hx5)

        # Decoder
        hx5d = self.stage5d(torch.cat((hx6up, hx5), 1))
        hx5dup = _upsample_like(hx5d, hx4)
        hx4d = self.stage4d(torch.cat((hx5dup, hx4), 1))
        hx4dup = _upsample_like(hx4d, hx3)
        hx3d = self.stage3d(torch.cat((hx4dup, hx3), 1))
        hx3dup = _upsample_like(hx3d, hx2)
        hx2d = self.stage2d(torch.cat((hx3dup, hx2), 1))
        hx2dup = _upsample_like(hx2d, hx1)
        hx1d = self.stage1d(torch.cat((hx2dup, hx1), 1))

        # Side outputs
        d1 = self.side1(hx1d)
        d2 = self.side2(hx2d)
        d2 = _upsample_like(d2, d1)
        d3 = self.side3(hx3d)
        d3 = _upsample_like(d3, d1)
        d4 = self.side4(hx4d)
        d4 = _upsample_like(d4, d1)
        d5 = self.side5(hx5d)
        d5 = _upsample_like(d5, d1)
        d6 = self.side6(hx6)
        d6 = _upsample_like(d6, d1)

        # Fusion
        d0 = self.outconv(torch.cat((d1, d2, d3, d4, d5, d6), 1))

        return torch.sigmoid(d0), torch.sigmoid(d1), torch.sigmoid(d2), torch.sigmoid(d3), torch.sigmoid(d4), torch.sigmoid(d5), torch.sigmoid(d6)


class SAMPPModule(nn.Module):
    """
    Saliency-Augmented Multi-pattern Pooling module.

    Implements 8 spatial pooling patterns with architecture matching the
    official CADB checkpoint structure.

    Each pattern has a specific spatial decomposition strategy and
    convolution layer with unique input/output dimensions.
    """

    def __init__(self, in_channels=512, out_channels=1024, num_patterns=8):
        super(SAMPPModule, self).__init__()
        self.num_patterns = num_patterns
        self.in_channels = in_channels
        self.out_channels = out_channels

        # Pattern-specific convolution layers matching checkpoint dimensions exactly
        # Each conv takes concatenated regional features + saliency as input
        # Input channels per pattern (from checkpoint):
        # [1296, 1296, 1373, 1373, 1296, 1296, 1324, 836]
        # Kernel sizes: (2,1), (1,2), (2,1), (2,1), (2,1), (2,2), (2,2), (3,3)
        # Note: bias=False to match checkpoint structure
        self.conv_list = nn.ModuleList([
            nn.Sequential(nn.Conv2d(1296, out_channels, kernel_size=(2, 1), bias=False)),  # Pattern 0
            nn.Sequential(nn.Conv2d(1296, out_channels, kernel_size=(1, 2), bias=False)),  # Pattern 1
            nn.Sequential(nn.Conv2d(1373, out_channels, kernel_size=(2, 1), bias=False)),  # Pattern 2
            nn.Sequential(nn.Conv2d(1373, out_channels, kernel_size=(2, 1), bias=False)),  # Pattern 3
            nn.Sequential(nn.Conv2d(1296, out_channels, kernel_size=(2, 1), bias=False)),  # Pattern 4
            nn.Sequential(nn.Conv2d(1296, out_channels, kernel_size=(2, 2), bias=False)),  # Pattern 5
            nn.Sequential(nn.Conv2d(1324, out_channels, kernel_size=(2, 2), bias=False)),  # Pattern 6
            nn.Sequential(nn.Conv2d(836, out_channels, kernel_size=(3, 3), bias=False)),   # Pattern 7
        ])

    def _get_regional_features(self, feature_map, saliency, pattern_idx, shared_features=None):
        """
        Extract regional features based on pattern spatial decomposition.

        Each pattern requires specific input dimensions matching the checkpoint:
        - Pattern 0: 1296 x 2 x 1 = 2592 total
        - Pattern 1: 1296 x 1 x 2 = 2592 total
        - Pattern 2: 1373 x 2 x 1 = 2746 total
        - Pattern 3: 1373 x 2 x 1 = 2746 total
        - Pattern 4: 1296 x 2 x 1 = 2592 total
        - Pattern 5: 1296 x 2 x 2 = 5184 total
        - Pattern 6: 1324 x 2 x 2 = 5296 total
        - Pattern 7: 836 x 3 x 3 = 7524 total

        Args:
            feature_map: CNN features [B, 512, H, W]
            saliency: Saliency map resized to match feature_map
            pattern_idx: Index of the pattern to compute
            shared_features: Optional dict with precomputed 'global_max', 'global_avg', 'sal_small'
        """
        B, C, H, W = feature_map.shape  # C=512, H=W=7 typically

        # Expected total elements per pattern (from checkpoint conv input shapes)
        expected_totals = [2592, 2592, 2746, 2746, 2592, 5184, 5296, 7524]
        expected_shapes = [(1296, 2, 1), (1296, 1, 2), (1373, 2, 1), (1373, 2, 1),
                          (1296, 2, 1), (1296, 2, 2), (1324, 2, 2), (836, 3, 3)]

        total_needed = expected_totals[pattern_idx]
        c_out, h_out, w_out = expected_shapes[pattern_idx]

        # Use precomputed shared features if provided, otherwise compute
        if shared_features is not None:
            global_max = shared_features['global_max']
            global_avg = shared_features['global_avg']
            sal_small = shared_features['sal_small']
        else:
            # Global pooled features (512 each)
            global_max = F.adaptive_max_pool2d(feature_map, 1).view(B, -1)
            global_avg = _adaptive_avg_pool2d(feature_map, 1).view(B, -1)
            # Downsample saliency to fixed size for consistent feature count
            sal_small = _adaptive_avg_pool2d(saliency, (4, 4)).view(B, -1)  # 16 values

        if pattern_idx in [0, 1, 4]:  # 2-region patterns (horizontal, vertical, center)
            # Split into 2 regions
            if pattern_idx == 0:  # Horizontal
                r1 = feature_map[:, :, :H//2, :]
                r2 = feature_map[:, :, H//2:, :]
            elif pattern_idx == 1:  # Vertical
                r1 = feature_map[:, :, :, :W//2]
                r2 = feature_map[:, :, :, W//2:]
            else:  # Center vs surround
                h_m, w_m = H // 4, W // 4
                r1 = feature_map[:, :, h_m:H-h_m, w_m:W-w_m]
                r2 = feature_map

            r1_max = F.adaptive_max_pool2d(r1, 1).view(B, -1)
            r1_avg = _adaptive_avg_pool2d(r1, 1).view(B, -1)
            r2_max = F.adaptive_max_pool2d(r2, 1).view(B, -1)
            r2_avg = _adaptive_avg_pool2d(r2, 1).view(B, -1)

            # Base features: 512*4 + 16 = 2064
            feat = torch.cat([r1_max, r1_avg, r2_max, r2_avg, sal_small], dim=1)

        elif pattern_idx in [2, 3]:  # Diagonal patterns (need 2746)
            # More features for diagonal patterns
            r1_max = F.adaptive_max_pool2d(feature_map[:, :, :H//2, :], 1).view(B, -1)
            r1_avg = _adaptive_avg_pool2d(feature_map[:, :, :H//2, :], 1).view(B, -1)
            r2_max = F.adaptive_max_pool2d(feature_map[:, :, H//2:, :], 1).view(B, -1)
            r2_avg = _adaptive_avg_pool2d(feature_map[:, :, H//2:, :], 1).view(B, -1)
            center = F.adaptive_max_pool2d(feature_map[:, :, H//4:3*H//4, W//4:3*W//4], 1).view(B, -1)

            # Base features: 512*5 + 16 = 2576
            feat = torch.cat([r1_max, r1_avg, r2_max, r2_avg, center, sal_small], dim=1)

        elif pattern_idx == 5:  # 2x2 quadrant (need 5184)
            q1 = F.adaptive_max_pool2d(feature_map[:, :, :H//2, :W//2], 1).view(B, -1)
            q2 = F.adaptive_max_pool2d(feature_map[:, :, :H//2, W//2:], 1).view(B, -1)
            q3 = F.adaptive_max_pool2d(feature_map[:, :, H//2:, :W//2], 1).view(B, -1)
            q4 = F.adaptive_max_pool2d(feature_map[:, :, H//2:, W//2:], 1).view(B, -1)
            q1a = _adaptive_avg_pool2d(feature_map[:, :, :H//2, :W//2], 1).view(B, -1)
            q2a = _adaptive_avg_pool2d(feature_map[:, :, :H//2, W//2:], 1).view(B, -1)
            q3a = _adaptive_avg_pool2d(feature_map[:, :, H//2:, :W//2], 1).view(B, -1)
            q4a = _adaptive_avg_pool2d(feature_map[:, :, H//2:, W//2:], 1).view(B, -1)
            center = F.adaptive_max_pool2d(feature_map[:, :, H//4:3*H//4, W//4:3*W//4], 1).view(B, -1)

            # Base features: 512*9 + 16 = 4624
            feat = torch.cat([q1, q2, q3, q4, q1a, q2a, q3a, q4a, center, sal_small], dim=1)

        elif pattern_idx == 6:  # 3x3 grid / rule of thirds (need 5296)
            h3, w3 = H // 3, W // 3
            regions = []
            for i in range(3):
                for j in range(3):
                    r = feature_map[:, :, max(0,i*h3):min(H,(i+1)*h3), max(0,j*w3):min(W,(j+1)*w3)]
                    regions.append(F.adaptive_max_pool2d(r, 1).view(B, -1))

            # Base features: 512*9 + 16 = 4624
            feat = torch.cat(regions + [sal_small], dim=1)

        elif pattern_idx == 7:  # Global pattern (need 7524)
            # More comprehensive features for global pattern
            sal_large = _adaptive_avg_pool2d(saliency, (8, 8)).view(B, -1)  # 64 values

            # Multiple pooling at different scales
            feats = [global_max, global_avg]
            for scale in [2, 3, 4]:
                pooled = _adaptive_avg_pool2d(feature_map, scale)
                feats.append(pooled.view(B, -1))

            # Saliency-weighted global
            sal_weight = F.interpolate(saliency, size=(H, W), mode='bilinear', align_corners=False)
            weighted = feature_map * sal_weight
            feats.append(_adaptive_avg_pool2d(weighted, 1).view(B, -1))

            # Base: 512 + 512 + 512*4 + 512*9 + 512*16 + 512 + 64 = large
            feat = torch.cat(feats + [sal_large], dim=1)

        else:
            feat = torch.cat([global_max, global_avg, sal_small], dim=1)

        # Pad or truncate to exact required size
        current_size = feat.shape[1]
        if current_size < total_needed:
            # Pad with repeated/tiled features
            padding_needed = total_needed - current_size
            # Repeat global features to pad
            pad_feat = global_max.repeat(1, (padding_needed // C) + 1)[:, :padding_needed]
            feat = torch.cat([feat, pad_feat], dim=1)
        elif current_size > total_needed:
            # Truncate
            feat = feat[:, :total_needed]

        # Reshape to expected spatial layout
        return feat.view(B, c_out, h_out, w_out)

    def forward(self, feature_map, saliency_map, pattern_weights):
        """
        Apply multi-pattern pooling weighted by pattern weights.

        Args:
            feature_map: CNN features [B, 512, H, W]
            saliency_map: Downsampled saliency [B, 1, H', W']
            pattern_weights: Learned pattern weights [B, num_patterns]

        Returns:
            Tuple of (aggregated features [B, out_channels], pattern features [B, num_patterns, out_channels])
        """
        B = feature_map.shape[0]

        # Resize saliency to match feature map
        saliency_resized = F.interpolate(
            saliency_map,
            size=feature_map.shape[2:],
            mode='bilinear',
            align_corners=False
        )

        # Precompute shared features once (15-25% speedup)
        shared_features = {
            'global_max': F.adaptive_max_pool2d(feature_map, 1).view(B, -1),
            'global_avg': _adaptive_avg_pool2d(feature_map, 1).view(B, -1),
            'sal_small': _adaptive_avg_pool2d(saliency_resized, (4, 4)).view(B, -1),
        }

        # Collect pattern features
        pattern_features = []
        for i in range(self.num_patterns):
            # Get regional features reshaped for this pattern's conv (pass precomputed features)
            regional_feat = self._get_regional_features(feature_map, saliency_resized, i, shared_features)
            # Apply pattern-specific convolution
            conv_out = self.conv_list[i](regional_feat)  # [B, out_channels, 1, 1]
            pattern_features.append(conv_out.view(B, -1))

        # Stack: [B, num_patterns, out_channels]
        pattern_features = torch.stack(pattern_features, dim=1)

        # Weight and aggregate
        weights = F.softmax(pattern_weights, dim=1).unsqueeze(2)

        # Weighted sum: [B, out_channels]
        aggregated = (pattern_features * weights).sum(dim=1)

        return aggregated, pattern_features


# =============================================================================
# SAMP-Net Main Architecture (matches checkpoint structure)
# =============================================================================

def build_resnet18_backbone(pretrained=False):
    """
    Build ResNet-18 backbone matching the checkpoint structure.

    The checkpoint uses: nn.Sequential(*list(resnet.children())[:-2])
    This removes avgpool and fc, keeping conv layers as backbone.0, backbone.1, etc.
    """
    resnet = models.resnet18(weights=models.ResNet18_Weights.DEFAULT if pretrained else None)
    # Remove avgpool and fc layers
    modules = list(resnet.children())[:-2]
    return nn.Sequential(*modules)


class SAMPNet(nn.Module):
    """
    SAMP-Net: Saliency-Augmented Multi-pattern Pooling Network.

    Architecture matches the official CADB checkpoint structure exactly:
    - ResNet-18 backbone (children[:-2] as Sequential)
    - Saliency map downsampling
    - SAMPPModule for pattern-based pooling (outputs 1024-dim features)
    - Pattern weight prediction layer: Linear(512, 8)
    - Attribute prediction: Linear(1024, 512) -> Linear(512, 6)
    - Composition score: Linear(1024, 1024) -> Linear(1024, 512) -> Linear(512, 5)

    Reference: https://github.com/bcmi/Image-Composition-Assessment-Dataset-CADB/tree/main/SAMPNet
    """

    def __init__(self, num_patterns=8, num_attributes=6, num_scores=5):
        super(SAMPNet, self).__init__()

        self.num_patterns = num_patterns
        self.num_attributes = num_attributes
        self.num_scores = num_scores

        # Backbone: ResNet-18 without avgpool/fc
        # Output: [B, 512, 7, 7] for 224x224 input
        self.backbone = build_resnet18_backbone(pretrained=False)

        # Saliency map downsampling (matches feature map spatial size)
        self.saliency_max = nn.Sequential(
            nn.MaxPool2d(kernel_size=3, stride=2, padding=1),
            nn.MaxPool2d(kernel_size=3, stride=2, padding=1)
        )

        # Pattern weight prediction: avgpool -> flatten -> Linear(512, 8)
        # Checkpoint shows pattern_weight_layer.3.weight: (8, 512)
        # Note: bias=False to match checkpoint
        self.pattern_weight_layer = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),  # 0
            nn.Flatten(),              # 1
            nn.ReLU(inplace=True),     # 2
            nn.Linear(512, num_patterns, bias=False)  # 3
        )

        # Pattern pooling module (outputs 1024-dim features)
        self.pattern_module = SAMPPModule(
            in_channels=512,
            out_channels=1024,
            num_patterns=num_patterns
        )

        # Attribute prediction head
        # Checkpoint: att_feature_layer.0.weight: (512, 1024)
        #             att_pred_layer.0.weight: (6, 512)
        # Note: bias=False to match checkpoint
        self.att_feature_layer = nn.Sequential(
            nn.Linear(1024, 512, bias=False),
            nn.ReLU(inplace=True),
            nn.Dropout(0.5)
        )
        self.att_pred_layer = nn.Sequential(
            nn.Linear(512, num_attributes, bias=False),
            nn.Sigmoid()
        )

        # Composition feature layer
        # Checkpoint: com_feature_layer.0.weight: (512, 1024)
        # Note: bias=False to match checkpoint
        self.com_feature_layer = nn.Sequential(
            nn.Linear(1024, 512, bias=False),
            nn.ReLU(inplace=True),
            nn.Dropout(0.5)
        )

        # Alpha prediction layer (outputs 2 values)
        # Checkpoint: alpha_predict_layer.0.weight: (2, 1024)
        # Note: bias=False to match checkpoint
        self.alpha_predict_layer = nn.Sequential(
            nn.Linear(1024, 2, bias=False),
            nn.Sigmoid()
        )

        # Final score distribution head
        # Checkpoint: com_pred_layer.0.weight: (1024, 1024)
        #             com_pred_layer.3.weight: (512, 1024)
        #             com_pred_layer.5.weight: (5, 512)
        # Note: bias=False to match checkpoint
        self.com_pred_layer = nn.Sequential(
            nn.Linear(1024, 1024, bias=False),     # 0
            nn.ReLU(inplace=True),                 # 1
            nn.Dropout(0.5),                       # 2
            nn.Linear(1024, 512, bias=False),      # 3
            nn.ReLU(inplace=True),                 # 4
            nn.Linear(512, num_scores, bias=False),  # 5
            nn.Softmax(dim=1)
        )

    def forward(self, x, saliency):
        """
        Forward pass with image and saliency map.

        Args:
            x: Image tensor [B, 3, 224, 224]
            saliency: Saliency map [B, 1, 224, 224]

        Returns:
            Tuple of (pattern_weights, attributes, score_distribution)
        """
        # Extract backbone features
        feature_map = self.backbone(x)  # [B, 512, 7, 7]

        # Predict pattern weights from features
        pattern_weights = self.pattern_weight_layer(feature_map)  # [B, num_patterns]

        # Downsample saliency to match feature spatial size
        sal_down = self.saliency_max(saliency)  # [B, 1, ~56, ~56]

        # Pattern-based pooling (outputs 1024-dim features)
        pattern_feat, all_pattern_feats = self.pattern_module(feature_map, sal_down, pattern_weights)

        # Attribute prediction
        att_feat = self.att_feature_layer(pattern_feat)
        attributes = self.att_pred_layer(att_feat)

        # Composition score prediction
        # Note: com_pred_layer takes the raw pattern_feat (1024-dim), not com_feature_layer output
        score_dist = self.com_pred_layer(pattern_feat)

        return pattern_weights, attributes, score_dist
