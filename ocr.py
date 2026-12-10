"""行驶证 OCR 双通道封装：腾讯云（主）+ 百度智能云（备）。

为什么要双通道：
- 腾讯云行驶证识别每月赠送 1000 次免费额度，超出后 0.15 元/次；
- 百度智能云行驶证识别最高 2000 次/月免费资源，超出后 0.04 元/次；
- 每天约 100 台的录入量，单靠一家会超出免费额度，两家叠加可基本覆盖，
  且百度单价更低，作为溢出通道更省钱。

说明（基于腾讯云 SDK 与官方文档）：
- 行驶证专用接口返回结构化字段，但【不返回字段级置信度】，
  仅返回整图告警码（复印件/翻拍/反光/模糊/边框不完整）。
- 因此本模块用「告警码 + 格式校验」提示人工核对，不虚构置信度数值。
- 官方标称行驶证总体识别准确率约 96%，并非 100%，识别结果必须人工复核。

腾讯云文档：https://cloud.tencent.com/document/api/866/36209
百度文档：https://cloud.baidu.com/doc/OCR/s/8k3h7y1z7
"""
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Tuple

# 告警码 → 中文说明（来源：腾讯云 VehicleLicenseOCR RecognizeWarnCode）
WARN_MAP = {
    -9102: "复印件",
    -9103: "翻拍件",
    -9104: "反光",
    -9105: "模糊",
    -9106: "边框不完整",
}

# 行驶证主页字段 → 本系统表单字段
FIELD_MAP = {
    "PlateNo": "plate_number",       # 号牌号码
    "VehicleType": "vehicle_type",   # 车辆类型
    "Owner": "owner",                # 所有人
    "Model": "brand_model",          # 品牌型号
    "Vin": "vin",                    # 车辆识别代号
    "EngineNo": "engine_number",     # 发动机号码
    "RegisterDate": "registration_date",  # 注册日期
    "UseCharacter": "use_nature",    # 使用性质
}

# 这些字段行驶证上没有，OCR 无法识别，需人工填写
MANUAL_FIELDS = [
    "manufacture_date", "passenger_count",
    "drive_type", "parking_type",
    "front_independent_suspension", "rear_independent_suspension",
    "manual_transmission", "air_suspension", "has_tail_lift",
    "introducer", "phone", "tail_lift_mass_kg", "air_suspension_axles",
]


# 百度智能云返回的中文键 → 本系统表单字段
BAIDU_FIELD_MAP = {
    "号牌号码": "plate_number",
    "车辆类型": "vehicle_type",
    "所有人": "owner",
    "品牌型号": "brand_model",
    "车辆识别代号": "vin",
    "发动机号码": "engine_number",
    "注册日期": "registration_date",
    "使用性质": "use_nature",
}


class OCRError(Exception):
    """OCR 调用失败，携带可向用户展示的中文信息。"""
    pass


class QuotaExhausted(OCRError):
    """当前通道额度耗尽 / 欠费，可切换到另一通道重试。"""
    pass


class ChannelUnavailable(OCRError):
    """当前通道鉴权失败或服务未开通，可切换到另一通道重试。"""
    pass


def _normalize_date(raw: str) -> str:
    """把腾讯云返回的注册日期统一成 YYYY-MM-DD，供 date 输入框使用。"""
    if not raw:
        return ""
    s = str(raw).strip()
    # 已是 2015-01-04 / 2015/01/04
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # 8 位紧凑 20150104
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    # 中文 2015年01月04日
    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s  # 无法解析则原样返回，提示人工核对


def _friendly_error(exc: Exception) -> str:
    """把腾讯云 SDK 异常转成中文提示。"""
    text = str(exc)
    code = ""
    m = re.search(r'Code:\s*([\w.]+)', text)
    if m:
        code = m.group(1)
    mapping = {
        "AuthFailure.SecretIdNotFound": "密钥 SecretId 不正确，请检查配置",
        "AuthFailure.SignatureFailure": "密钥 SecretKey 不正确，请检查配置",
        "AuthFailure": "腾讯云鉴权失败，请检查密钥配置",
        "FailedOperation.NoFreeAmount": "腾讯云 OCR 免费额度已用完或账户欠费，请前往控制台充值",
        "FailedOperation.InvalidImage": "图片无法识别，请重新拍摄清晰的行驶证主页",
        "FailedOperation.EmptyImageError": "图片内容为空，请重新拍照",
        "FailedOperation.ImageDecodeFailed": "图片解码失败，请重新拍摄清晰的行驶证主页",
        "FailedOperation.ImageBlur": "图片模糊，请重新拍摄清晰的行驶证主页",
        "FailedOperation.ImageNoText": "图片中未检测到文字，请确认拍的是行驶证主页",
        "FailedOperation.ImageSizeTooLarge": "图片尺寸过大，请重新拍照",
        "FailedOperation.NoVehicleLicenseError": "上传的图片不是行驶证，请重新拍摄",
        "FailedOperation.LicenseMultiCardError": "图片中有多张卡证，请单面拍摄或一正一反同框",
        "FailedOperation.UnOpenError": "服务未开通，请先在腾讯云控制台开通行驶证识别",
        "FailedOperation.OcrFailed": "OCR 识别失败，请稍后重试",
        "ResourceUnavailable.InArrears": "账号已欠费，请前往腾讯云控制台充值",
        "ResourceUnavailable.ResourcePackageRunOut": "资源包已耗尽，请购买或等待下月免费额度",
        "ResourceInsufficient": "腾讯云 OCR 额度不足，请检查账户余额",
        "InvalidParameter.ImageBase64": "图片数据无效，请重新拍照",
        "RequestLimitExceeded": "调用过于频繁，请稍后再试",
    }
    for k, v in mapping.items():
        if k in code or k in text:
            return v
    # 兜底：截短原始信息，避免过长
    return "OCR 识别失败：" + text[:120]


def recognize_license_front(image_base64: str, secret_id: str,
                            secret_key: str, region: str = "ap-guangzhou") -> Dict[str, Any]:
    """识别行驶证主页，返回结构化字段与核对提示。

    Args:
        image_base64: 纯 base64 字符串（不含 data:image/...;base64, 前缀）
        secret_id / secret_key: 腾讯云 API 密钥
        region: 腾讯云地域

    Returns:
        {
          "fields": {表单字段: 值},          # 仅含识别到的非空字段
          "raw": {...},                       # 原始接口字段（便于核对）
          "warnings": [中文告警],             # 整图告警
          "checks": [中文核对提示],           # 格式校验提示
          "need_review": bool,                # 是否建议人工复核
          "request_id": str,
        }
    Raises:
        OCRError: 配置缺失或调用失败
    """
    if not secret_id or not secret_key:
        raise OCRError("管理员尚未配置腾讯云 OCR 密钥，请联系管理员在管理后台填写")
    if not image_base64:
        raise OCRError("图片数据为空，请重新拍照")

    try:
        from tencentcloud.common import credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.ocr.v20181119 import ocr_client, models
    except ImportError:
        raise OCRError("服务端缺少腾讯云 SDK，请执行 pip install tencentcloud-sdk-python")

    try:
        cred = credential.Credential(secret_id, secret_key)
        http_profile = HttpProfile()
        http_profile.endpoint = "ocr.tencentcloudapi.com"
        # 兼容使用自定义 CA 证书的环境（如沙箱代理）：SDK 默认用 certifi，
        # 若环境指定了 REQUESTS_CA_BUNDLE 则应遵循，否则会报 SSL 证书校验失败。
        import os
        ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
        if ca_bundle and os.path.exists(ca_bundle):
            http_profile.certification = ca_bundle
        client_profile = ClientProfile()
        client_profile.httpProfile = http_profile
        client = ocr_client.OcrClient(cred, region, client_profile)

        req = models.VehicleLicenseOCRRequest()
        req.ImageBase64 = image_base64
        req.CardSide = "FRONT"  # 主页
        resp = client.VehicleLicenseOCR(req)
    except Exception as e:
        msg = _friendly_error(e)
        # 额度类错误单独抛出，供双通道自动切换
        if any(k in str(e) for k in ("NoFreeAmount", "ResourcePackageRunOut",
                                     "ResourceInsufficient", "InArrears")):
            raise QuotaExhausted(msg)
        # 鉴权类错误说明该通道当前不可用，同样允许切换
        if "AuthFailure" in str(e):
            raise ChannelUnavailable(msg)
        raise OCRError(msg)

    front = resp.FrontInfo
    raw: Dict[str, Any] = {}
    if front is not None:
        for api_field in FIELD_MAP:
            raw[api_field] = getattr(front, api_field, None) or ""

    # 字段映射与清洗
    fields: Dict[str, Any] = {}
    for api_field, form_field in FIELD_MAP.items():
        val = (raw.get(api_field) or "").strip()
        if not val:
            continue
        if form_field == "registration_date":
            val = _normalize_date(val)
        fields[form_field] = val

    # 告警码
    warnings: list = []
    for code in (resp.RecognizeWarnCode or []):
        label = WARN_MAP.get(code)
        if label:
            warnings.append(f"检测到{label}，建议重新拍摄或人工核对")

    # 格式校验（替代字段级置信度）
    checks = _build_checks(fields)

    need_review = bool(warnings) or bool(checks)
    return {
        "fields": fields,
        "raw": raw,
        "warnings": warnings,
        "checks": checks,
        "need_review": need_review,
        "request_id": getattr(resp, "RequestId", "") or "",
        "manual_fields": MANUAL_FIELDS,
        "accuracy_note": "行驶证识别准确率约96%，非100%，所有字段请人工核对后再提交",
        "provider": "tencent",
        "provider_label": "腾讯云",
    }


def _build_checks(fields: Dict[str, Any]) -> list:
    """对识别结果做格式校验，替代云厂商不提供的字段级置信度。"""
    checks: list = []
    vin = fields.get("vin", "")
    if vin and not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin, flags=re.I):
        checks.append(f"VIN 码“{vin}”不是标准 17 位格式，请人工核对")
    plate = fields.get("plate_number", "")
    if plate and len(plate) < 5:
        checks.append(f"号牌号码“{plate}”偏短，请人工核对")
    if not fields:
        checks.append("未识别到有效字段，请确认拍摄的是行驶证主页")
    return checks


# ==================== 百度智能云通道 ====================

BAIDU_TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
BAIDU_OCR_URL = "https://aip.baidubce.com/rest/2.0/ocr/v1/vehicle_license"

# 百度错误码 → 中文提示（来源：百度 OCR 错误码文档）
BAIDU_ERROR_MAP = {
    17: "百度 OCR 当日免费额度已用完，请明日再试或改用腾讯云通道",
    18: "调用过于频繁，请稍后再试",
    19: "百度 OCR 本月免费额度已用完，请改用腾讯云通道",
    100: "参数错误，请重新拍照",
    110: "百度 API Key 无效，请检查配置",
    111: "百度 Access Token 已过期，请重新识别",
    216630: "OCR 识别失败，请重新拍摄",
    216634: "图片中未检测到文字，请确认拍的是行驶证主页",
    282003: "缺少必要参数，请重新拍照",
    282103: "未检测到行驶证，请确认拍摄的是行驶证主页并重新拍摄",
    282110: "图片格式不支持，请使用 JPG/PNG 格式",
    282112: "图片中未检测到行驶证，请重新拍摄主页",
    282810: "图片尺寸过大，请重新拍照",
}

# 百度额度类错误码：可切换腾讯通道
BAIDU_QUOTA_CODES = {17, 19}

_baidu_token_cache = {"token": "", "expire_at": 0.0}
_token_lock = threading.Lock()

# 通道用量计数（本地估算，按自然月统计，用于提前避开付费溢出）
_usage_lock = threading.Lock()
USAGE_PATH = Path(os.path.dirname(os.path.abspath(__file__))) / "data" / "ocr_usage.json"


def set_usage_path(path) -> None:
    """测试时替换计数文件位置。"""
    global USAGE_PATH
    USAGE_PATH = Path(path)


def _load_usage() -> Dict[str, Any]:
    try:
        if USAGE_PATH.exists():
            return json.loads(USAGE_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_usage(data: Dict[str, Any]) -> None:
    try:
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        USAGE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except Exception:
        pass  # 计数失败不影响识别主流程


def get_usage(month: str = "") -> Dict[str, int]:
    """返回指定月份（默认本月，格式 YYYY-MM）各通道的调用次数。"""
    month = month or datetime.now().strftime("%Y-%m")
    with _usage_lock:
        return dict(_load_usage().get(month, {}))


def _incr_usage(provider: str) -> None:
    month = datetime.now().strftime("%Y-%m")
    with _usage_lock:
        data = _load_usage()
        cur = data.get(month, {})
        cur[provider] = int(cur.get(provider, 0)) + 1
        data[month] = cur
        # 只保留最近 6 个月，避免文件膨胀
        for k in sorted(data.keys())[:-6]:
            data.pop(k, None)
        _save_usage(data)


def reset_baidu_token() -> None:
    """清空百度 token 缓存（更换密钥后调用）。"""
    with _token_lock:
        _baidu_token_cache["token"] = ""
        _baidu_token_cache["expire_at"] = 0.0


def _baidu_token(api_key: str, secret_key: str) -> str:
    """获取并缓存百度 access_token（有效期约 30 天）。"""
    now = time.time()
    with _token_lock:
        if _baidu_token_cache["token"] and _baidu_token_cache["expire_at"] > now + 120:
            return _baidu_token_cache["token"]
        try:
            import requests
        except ImportError:
            raise OCRError("服务端缺少 requests 库，请执行 pip install requests")
        ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
        verify = ca if (ca and os.path.exists(ca)) else True
        try:
            resp = requests.post(
                BAIDU_TOKEN_URL,
                params={
                    "grant_type": "client_credentials",
                    "client_id": api_key,
                    "client_secret": secret_key,
                },
                timeout=(5, 15), verify=verify,
            )
            data = resp.json()
        except Exception as e:
            raise ChannelUnavailable(f"百度 OCR 鉴权请求失败：{str(e)[:120]}")
        if not data.get("access_token"):
            err = (data.get("error") or "").strip()
            desc = (data.get("error_description") or "").strip()
            if err == "invalid_client" and "unknown client id" in desc.lower():
                msg = "百度鉴权失败：API Key 不存在，请检查是否复制完整、是否填错位置"
            elif err == "invalid_client":
                msg = ("百度鉴权失败：API Key 与 Secret Key 不匹配。"
                       "请确认两者来自同一个应用的同一行，不要用「访问密钥」页面的 AK/SK")
            else:
                msg = f"百度鉴权失败：{desc or err or '请检查 API Key 与 Secret Key'}"
            raise ChannelUnavailable(msg)
        _baidu_token_cache["token"] = data["access_token"]
        _baidu_token_cache["expire_at"] = now + int(data.get("expires_in") or 2592000)
        return data["access_token"]


def recognize_license_baidu(image_base64: str, api_key: str,
                            secret_key: str) -> Dict[str, Any]:
    """百度智能云行驶证识别（主页）。返回结构与腾讯通道一致。"""
    if not api_key or not secret_key:
        raise OCRError("管理员尚未配置百度 OCR 密钥，请联系管理员在管理后台填写")
    if not image_base64:
        raise OCRError("图片数据为空，请重新拍照")

    try:
        import requests
    except ImportError:
        raise OCRError("服务端缺少 requests 库，请执行 pip install requests")

    token = _baidu_token(api_key, secret_key)
    ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
    verify = ca if (ca and os.path.exists(ca)) else True
    try:
        resp = requests.post(
            BAIDU_OCR_URL,
            params={"access_token": token},
            data={"image": image_base64, "vehicle_license_side": "front"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=(5, 20), verify=verify,
        )
        data = resp.json()
    except Exception as e:
        raise OCRError(f"百度 OCR 请求失败：{str(e)[:120]}")

    if data.get("error_code"):
        code = int(data.get("error_code") or 0)
        msg = BAIDU_ERROR_MAP.get(code) or f"百度 OCR 识别失败（错误码 {code}）：{data.get('error_msg', '')}"
        if code in BAIDU_QUOTA_CODES:
            raise QuotaExhausted(msg)
        if code in (110, 111):
            raise ChannelUnavailable(msg)
        raise OCRError(msg)

    words = data.get("words_result") or {}
    raw: Dict[str, Any] = {}
    fields: Dict[str, Any] = {}
    for cn_key, form_field in BAIDU_FIELD_MAP.items():
        item = words.get(cn_key)
        val = ""
        if isinstance(item, dict):
            val = (item.get("words") or "").strip()
        elif isinstance(item, str):
            val = item.strip()
        raw[cn_key] = val
        if not val:
            continue
        if form_field == "registration_date":
            val = _normalize_date(val)
        fields[form_field] = val

    checks = _build_checks(fields)
    return {
        "fields": fields,
        "raw": raw,
        "warnings": [],
        "checks": checks,
        "need_review": bool(checks),
        "request_id": str(data.get("log_id", "")),
        "manual_fields": MANUAL_FIELDS,
        "accuracy_note": "行驶证识别准确率约96%，非100%，所有字段请人工核对后再提交",
        "provider": "baidu",
        "provider_label": "百度智能云",
    }


def _tencent_ready(cfg: Dict[str, Any]) -> bool:
    return bool(cfg.get("ocr_secret_id") and cfg.get("ocr_secret_key"))


def _baidu_ready(cfg: Dict[str, Any]) -> bool:
    return bool(cfg.get("baidu_api_key") and cfg.get("baidu_secret_key"))


def _remaining(provider: str, cfg: Dict[str, Any]) -> int:
    """本月该通道剩余免费次数（按本地计数估算，仅用于提前切换）。"""
    quota = int(cfg.get("baidu_free_quota" if provider == "baidu" else "tencent_free_quota") or 0)
    if quota <= 0:
        return 999999
    used = get_usage().get(provider, 0)
    return max(quota - used, 0)


def recognize_license_auto(image_base64: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """按配置与剩余免费额度自动选择通道。

    ocr_provider: auto（默认，腾讯优先、超额切百度）| tencent | baidu
    """
    provider = (cfg.get("ocr_provider") or "auto").lower()
    if provider not in ("auto", "tencent", "baidu"):
        provider = "auto"

    t_ok, b_ok = _tencent_ready(cfg), _baidu_ready(cfg)
    if not t_ok and not b_ok:
        raise OCRError("管理员尚未配置 OCR 密钥，请联系管理员在管理后台填写")

    if provider == "tencent" and not t_ok:
        raise OCRError("已指定腾讯云通道，但腾讯云密钥未配置")
    if provider == "baidu" and not b_ok:
        raise OCRError("已指定百度通道，但百度密钥未配置")

    # 自动模式下的首选通道：腾讯优先，免费额度用尽后走百度
    skip_note = ""
    if provider == "auto":
        if t_ok and (not b_ok or _remaining("tencent", cfg) > 0):
            order = ["tencent"]
            if b_ok:
                order.append("baidu")
        elif b_ok:
            order = ["baidu"]
            if t_ok:
                order.append("tencent")
                skip_note = "腾讯云本月免费额度已用尽，本次由百度智能云识别"
        else:
            order = ["tencent"]
    else:
        order = [provider]

    last_err = None
    for idx, name in enumerate(order):
        try:
            if name == "tencent":
                res = recognize_license_front(
                    image_base64,
                    cfg.get("ocr_secret_id", ""),
                    cfg.get("ocr_secret_key", ""),
                    cfg.get("ocr_region", "ap-guangzhou"),
                )
            else:
                res = recognize_license_baidu(
                    image_base64,
                    cfg.get("baidu_api_key", ""),
                    cfg.get("baidu_secret_key", ""),
                )
            _incr_usage(name)
            notes = list(res.get("checks") or [])
            if idx > 0:
                prev = "腾讯云" if order[0] == "tencent" else "百度智能云"
                reason = "额度已用尽" if isinstance(last_err, QuotaExhausted) else "当前不可用"
                notes.append(f"{prev}{reason}，本次已改用{res['provider_label']}识别")
            elif skip_note:
                notes.append(skip_note)
            if notes:
                res["checks"] = notes
                res["need_review"] = True
            return res
        except (QuotaExhausted, ChannelUnavailable) as e:
            last_err = e
            continue  # 额度 / 鉴权问题，换下一通道
        except OCRError as e:
            raise e  # 图片质量等业务错误，换通道也无意义

    raise OCRError(str(last_err) if last_err else "OCR 识别失败，请稍后重试")
