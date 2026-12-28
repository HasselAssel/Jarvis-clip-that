import torch
from torch import nn


class DSConv(nn.Sequential):
    def __init__(self, in_channels, out_channels,
                 stride=1, dilation=1):
        super().__init__(
            nn.Conv2d(
                in_channels,
                in_channels,
                kernel_size=3,
                stride=stride,
                padding=(1, dilation),
                dilation=(1, dilation),
                groups=in_channels,
                bias=False,
            ),
            nn.BatchNorm2d(in_channels),
            nn.ReLU(),

            nn.Conv2d(
                in_channels,
                out_channels,
                kernel_size=1,
                bias=False,
            ),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(),
        )


class WakeWordModel(nn.Module):
    def __init__(self):
        super().__init__()

        self.features = nn.Sequential(
            nn.Conv2d(
                1, 32,
                kernel_size=5,
                stride=2,
                padding=2,
                bias=False,
            ),
            nn.BatchNorm2d(32),
            nn.ReLU(),

            DSConv(32, 48, stride=2),
            DSConv(48, 64, stride=2),
            DSConv(64, 96, stride=2),
            DSConv(96, 96, dilation=2),
            DSConv(96, 128, dilation=4),
        )

        self.classifier = nn.Sequential(
            nn.AdaptiveAvgPool2d((1, 4)),
            nn.Flatten(),
            nn.Dropout(0.2),
            nn.Linear(128 * 4, 1),
        )

    def forward(self, x):
        x = self.features(x)
        x = self.classifier(x)
        return x.squeeze(-1)


if __name__ == "__main__":
    model = WakeWordModel()
    x = torch.randn(8, 1, 40, 247)

    print(model(x).shape)
    print(sum(p.numel() for p in model.parameters()))
