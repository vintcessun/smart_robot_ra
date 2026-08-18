"""具身智能后端 (embodied-AI backend).

薄层架构 (thin-layer architecture)：每个可替换的层都是一个独立文件。
数据流：

    机器人 (ESP32-S3)  ──TCP 裸PCM 16k──▶  RobotAudioInput ─┐
                                                            ├─▶ QwenOmniRealtime ─▶ DownlinkResampler ─▶ RobotAudioOutput ──TCP 16k──▶ 机器人喇叭
    局域网摄像头 (IP cam) ──1fps JPEG──▶  CameraProducer  ─┘

所有中间格式转换 (重采样 24k→16k、JPEG 编码、限帧到 1fps) 都由 processors/ 下的
独立薄层负责。每层只做一件事，可以整文件替换而不动其它层。
"""

__all__ = ["__version__"]
__version__ = "0.1.0"
