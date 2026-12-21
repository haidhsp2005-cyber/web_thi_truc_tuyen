"""
Exam Builder Router - Tạo, quản lý và nhập đề thi từ file/văn bản
"""
import io
import re
import json
import uuid
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, HTTPException, Query, Request, UploadFile, File, Body
from fastapi.responses import JSONResponse, Response, StreamingResponse, FileResponse

from ..database import load_exam, save_exam_record, delete_exam_record, get_connection, get_cached_exam, safe_parse_json, EXAMS_DIR, DATA_DIR, heal_exam_data, convert_bytes_to_base64_data_uri, store_exam_image, file_url_to_base64, is_exam_published

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/exam-builder", tags=["exam-builder"])

DATA_DIR = EXAMS_DIR
STATIC_DIR = Path(__file__).parent.parent.parent / "static"
UPLOADS_DIR = STATIC_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)



_EXAM_FILES_CACHE = {
    "all": None,
    "time": 0.0
}

def invalidate_exam_list_cache():
    global _EXAM_FILES_CACHE
    _EXAM_FILES_CACHE["all"] = None
    _EXAM_FILES_CACHE["time"] = 0.0

def _list_exam_files(current_user: dict = None, force_refresh: bool = False) -> List[dict]:
    """Lấy danh sách tất cả đề thi từ bảng SQLite/PostgreSQL exams và thư mục data/ (không bao giờ mất đề, không tải lại đề đã xóa)."""
    global _EXAM_FILES_CACHE
    import time, copy
    from ..database import get_config, USE_POSTGRES

    now = time.time()
    if not force_refresh and _EXAM_FILES_CACHE["all"] is not None and (now - _EXAM_FILES_CACHE["time"] < 15.0):
        exams_map = copy.deepcopy(_EXAM_FILES_CACHE["all"])
    else:
        deleted_exams = set()
        try:
            d_cfg = get_config("deleted_exams", [])
            if isinstance(d_cfg, list):
                deleted_exams = set(d_cfg)
        except Exception:
            pass

        exams_map = {}

        # Bản đồ tên đầy đủ của giáo viên ra đề
        user_name_map = {}
        try:
            from ..database import get_all_users
            for u in get_all_users():
                uname = (u.get("username") or "").strip().lower()
                fname = (u.get("full_name") or "").strip()
                if uname and fname:
                    user_name_map[uname] = fname
        except Exception:
            pass

        # 1. Quét từ bảng CSDL (PostgreSQL / SQLite) - Mới nhất lên đầu (ORDER BY updated_at DESC)
        try:
            conn = get_connection()
            c = conn.cursor()
            try:
                c.execute("SELECT id, title, subject, grade, created_by, is_online_exam, data_json FROM exams ORDER BY updated_at DESC")
            except Exception:
                c.execute("SELECT id, title, subject, grade, created_by, is_online_exam, data_json FROM exams")
            from ..database import safe_parse_json, set_cached_exam
            for r in c.fetchall():
                try:
                    eid = str(r[0]).strip()
                    if eid in deleted_exams or f"exam_{eid}" in deleted_exams or eid.replace("exam_", "") in deleted_exams:
                        continue
                    cached = get_cached_exam(eid)
                    if not cached and len(r) > 6 and r[6]:
                        cached = safe_parse_json(r[6], default={})
                        if cached:
                            set_cached_exam(eid, cached)
                    if not cached:
                        cached = {}

                    creator = (r[4] or cached.get("created_by") or "").strip()
                    author = cached.get("author_name") or cached.get("author") or user_name_map.get(creator.lower()) or creator
                    if not author or author.lower() in ("admin", "root", "system", "quản trị viên mặc định", "quản trị viên"):
                        author = "GV THPT Long Cang"
                    is_bank = bool(cached.get("is_bank", False)) or bool(cached.get("bank_config", {}).get("enabled", False))
                    is_online = bool(r[5]) if len(r) > 5 and r[5] is not None else bool(cached.get("is_online_exam", False))

                    parts = cached.get("parts", {})
                    p1_count = len(parts.get("part1", {}).get("questions", []))
                    p2_count = len(parts.get("part2", {}).get("questions", []))
                    p3_count = len(parts.get("part3", {}).get("questions", []))
                    p4_count = len(parts.get("part4", {}).get("questions", []))

                    if p1_count == 0 and p2_count == 0 and p3_count == 0 and p4_count == 0:
                        raw_qs = cached.get("questions", [])
                        if raw_qs:
                            p1_count = len(raw_qs)

                    exams_map[eid] = {
                        "file": eid,
                        "id": eid,
                        "title": cached.get("title") or r[1] or eid,
                        "subject": cached.get("subject") or r[2] or "Khác",
                        "grade": str(cached.get("grade") or r[3] or ""),
                        "duration_minutes": cached.get("duration_minutes", 45),
                        "part1_count": p1_count,
                        "part2_count": p2_count,
                        "part3_count": p3_count,
                        "part4_count": p4_count,
                        "created_by": creator,
                        "author_name": author,
                        "is_online_exam": is_online,
                        "is_published": is_exam_published(cached.get("is_published", True)),
                        "is_bank": is_bank,
                        "bank_config": cached.get("bank_config", {}),
                        "limit_attempts": bool(cached.get("limit_attempts", False)),
                        "max_attempts": int(cached.get("max_attempts") or 1),
                    }
                except Exception:
                    pass
            conn.close()
        except Exception as ex:
            logger.warning(f"Lỗi đọc danh sách đề từ CSDL: {ex}")

        # 2. Quét thêm từ các file JSON trong EXAMS_DIR (chỉ cho các mẫu chuẩn hoặc khi không dùng PostgreSQL)
        for f in sorted(EXAMS_DIR.glob("*.json")):
            if f.name.endswith(".sqlite"):
                continue
            try:
                stem = f.stem
                if stem in deleted_exams or f"exam_{stem}" in deleted_exams or stem.replace("exam_", "") in deleted_exams:
                    continue
                if USE_POSTGRES and stem not in ("sample_exam", "exam_toan_12_101"):
                    continue

                data = json.loads(f.read_text(encoding="utf-8"))
                eid = data.get("id", f.stem)
                if eid in deleted_exams or f"exam_{eid}" in deleted_exams or eid.replace("exam_", "") in deleted_exams:
                    continue
                if eid not in exams_map:
                    is_bank = bool(data.get("is_bank", False)) or bool(data.get("bank_config", {}).get("enabled", False))
                    bank_cfg = {}
                    if is_bank:
                        from ..services.bank_service import normalize_bank_config
                        bank_cfg = normalize_bank_config(data)
                    creator = (data.get("created_by") or "").strip()
                    author = data.get("author_name") or data.get("author") or user_name_map.get(creator.lower()) or creator
                    if not author or author.lower() in ("admin", "root", "system", "quản trị viên mặc định", "quản trị viên"):
                        author = "GV THPT Long Cang"
                    exams_map[eid] = {
                        "file": f.stem,
                        "id": eid,
                        "title": data.get("title", f.stem),
                        "subject": data.get("subject", "Khác"),
                        "grade": str(data.get("grade", "")),
                        "duration_minutes": data.get("duration_minutes", 45),
                        "part1_count": len(data.get("parts", {}).get("part1", {}).get("questions", [])),
                        "part2_count": len(data.get("parts", {}).get("part2", {}).get("questions", [])),
                        "part3_count": len(data.get("parts", {}).get("part3", {}).get("questions", [])),
                        "part4_count": len(data.get("parts", {}).get("part4", {}).get("questions", [])),
                        "created_by": creator,
                        "author_name": author,
                        "is_online_exam": bool(data.get("is_online_exam", False)),
                        "is_published": is_exam_published(data.get("is_published")),
                        "is_bank": is_bank,
                        "bank_config": bank_cfg if is_bank else data.get("bank_config", {}),
                        "limit_attempts": bool(data.get("limit_attempts", False)),
                        "max_attempts": int(data.get("max_attempts") or 1),
                    }
            except Exception as e:
                logger.warning(f"Bỏ qua file {f.name}: {e}")

        _EXAM_FILES_CACHE["all"] = copy.deepcopy(exams_map)
        _EXAM_FILES_CACHE["time"] = now

    exams_list = list(exams_map.values())

    # RBAC: PHÂN LẬP ĐỀ THI THEO TÀI KHOẢN GIÁO VIÊN
    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        user_username = (current_user.get('username') or '').strip().lower()
        exams_list = [
            e for e in exams_list 
            if (e.get('created_by') or '').strip().lower() == user_username
        ]

    return exams_list

@router.get("/list")
async def list_exams(request: Request, include_unpublished: bool = False, published_only: bool = True):
    """Danh sách đề thi. Mặc định CHỈ trả về đề đã xuất bản. Chỉ Admin/Giáo viên có yêu cầu rõ ràng include_unpublished=True mới xem được đề ẩn."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    force_refresh = bool(request.query_params.get("_t") or request.query_params.get("refresh") or request.query_params.get("nocache"))
    exams = _list_exam_files(current_user, force_refresh=force_refresh)
    
    # Chỉ cho phép xem đề chưa xuất bản nếu là admin/giáo viên đã đăng nhập và yêu cầu include_unpublished=True
    allow_unpublished = bool(current_user and include_unpublished and not published_only)
    if not allow_unpublished:
        exams = [
            e for e in exams 
            if is_exam_published(e.get("is_published"))
        ]
    return JSONResponse(
        content={"exams": exams},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    )


@router.get("/get/{exam_id}")
async def get_exam_full(exam_id: str):
    """Lấy toàn bộ đề thi kể cả đáp án (cho giáo viên chỉnh sửa)."""
    data = load_exam(exam_id)
    if data:
        return data
    raise HTTPException(404, "Không tìm thấy đề thi!")


@router.get("/sample/pdf-exam")
async def get_pdf_sample_exam():
    """Lấy mẫu đề thi Toán 12 chuẩn theo đúng file PDF người dùng gửi."""
    path = DATA_DIR / "exam_toan_12_101.json"
    if not path.exists():
        raise HTTPException(404, "File mẫu chưa được tạo!")
    return json.loads(path.read_text(encoding="utf-8"))


@router.post("/sample/add-to-system")
async def add_sample_exam_to_system():
    """Thêm đề thi mẫu chuẩn GDPT 2026 (Toán 12 - Mã 101) vào danh sách đề thi hệ thống."""
    src = DATA_DIR / "exam_toan_12_101.json"
    if not src.exists():
        raise HTTPException(404, "Không tìm thấy file mẫu đề thi Toán 12!")
    data = json.loads(src.read_text(encoding="utf-8"))
    save_exam_record(data); invalidate_exam_list_cache()
    src.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "success": True,
        "message": "Đã thêm Đề thi mẫu chuẩn GDPT 2026 (Môn Toán 12 - Mã 101) vào hệ thống thành công!",
        "exam_id": data.get("id", "exam_toan_12_101"),
        "exam": data
    }


@router.post("/bank-config")
async def save_bank_config(request: Request, payload: dict):
    """Lưu cấu hình Ngân hàng câu hỏi (bốc đề ngẫu nhiên theo từng học sinh)."""
    exam_id = payload.get("exam_id")
    if not exam_id:
        raise HTTPException(400, "Thiếu mã đề thi (exam_id)!")
    
    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi trên hệ thống!")

    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))
    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa đề thi của giáo viên khác!")

    cfg = payload.get("bank_config") or {}
    enabled = bool(cfg.get("enabled", False))
    exam["is_bank"] = enabled
    exam["bank_config"] = cfg
    
    save_exam_record(exam)
    invalidate_exam_list_cache()
    return {
        "success": True,
        "message": f"Đã cập nhật cấu hình Ngân hàng câu hỏi cho đề '{exam.get('title')}' thành công!",
        "is_bank": enabled,
        "bank_config": cfg
    }


@router.get("/bank-preview/{exam_id}")
async def preview_bank_draw(
    exam_id: str, 
    seed: Optional[int] = None,
    p1: Optional[int] = None,
    p2: Optional[int] = None,
    p3: Optional[int] = None,
    p4: Optional[int] = None
):
    """Xem thử 1 đề mẫu bốc ngẫu nhiên từ Ngân hàng đề thi."""
    import copy
    from ..services.bank_service import generate_student_exam_from_bank, normalize_bank_config
    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")
    if seed is None:
        import random
        seed = random.randint(100000, 999999)

    temp_exam = copy.deepcopy(exam)
    # Áp dụng số câu tạm thời đang cấu hình trên giao diện nếu có
    if p1 is not None or p2 is not None or p3 is not None or p4 is not None:
        cfg = temp_exam.get("bank_config") or {}
        cfg["enabled"] = True
        if p1 is not None: cfg["part1_draw"] = p1
        if p2 is not None: cfg["part2_draw"] = p2
        if p3 is not None: cfg["part3_draw"] = p3
        if p4 is not None: cfg["part4_draw"] = p4
        cfg["total_draw"] = (p1 or 0) + (p2 or 0) + (p3 or 0) + (p4 or 0)
        temp_exam["is_bank"] = True
        temp_exam["bank_config"] = cfg
    else:
        # Nếu chưa bật is_bank, tạm bật để xem thử đề bốc
        if not temp_exam.get("is_bank") and not temp_exam.get("bank_config", {}).get("enabled"):
            temp_exam["is_bank"] = True
            cfg = temp_exam.get("bank_config") or {}
            cfg["enabled"] = True
            temp_exam["bank_config"] = cfg

    drawn = generate_student_exam_from_bank(temp_exam, seed)
    cfg = normalize_bank_config(temp_exam)
    return {
        "success": True,
        "seed": seed,
        "bank_config": cfg,
        "drawn_exam": drawn
    }



def _is_run_red_or_marked(run) -> tuple[bool, bool]:
    """Kiểm tra xem run trong file Word có màu đỏ hoặc gạch chân không."""
    is_red = False
    is_underline = False

    # 1. run.font.color.rgb
    try:
        if run.font and run.font.color and run.font.color.rgb:
            s = str(run.font.color.rgb).upper().strip()
            if len(s) == 6:
                r = int(s[0:2], 16)
                g = int(s[2:4], 16)
                b = int(s[4:6], 16)
                if (r >= 150 and g <= 115 and b <= 115) or (r > 1.8 * max(g, b, 1) and r > 120):
                    is_red = True
    except Exception:
        pass

    # 2. XML w:color
    if not is_red:
        try:
            colors = run._r.xpath('./w:rPr/w:color/@w:val')
            for c in colors:
                c_str = str(c).upper().strip()
                if c_str in ("FF0000", "RED", "C00000", "ED1C24", "E00000", "D00000", "FF3333", "E60000", "FF1A1A", "FF0033"):
                    is_red = True
                    break
                if len(c_str) == 6:
                    try:
                        r = int(c_str[0:2], 16)
                        g = int(c_str[2:4], 16)
                        b = int(c_str[4:6], 16)
                        if (r >= 150 and g <= 115 and b <= 115) or (r > 1.8 * max(g, b, 1) and r > 120):
                            is_red = True
                            break
                    except Exception:
                        pass
        except Exception:
            pass

    # 3. Highlight đỏ
    if not is_red:
        try:
            hl = run._r.xpath('./w:rPr/w:highlight/@w:val')
            if hl and str(hl[0]).lower() in ("red", "darkred"):
                is_red = True
        except Exception:
            pass

    # 4. Underline
    try:
        if run.underline or (run.font and run.font.underline):
            is_underline = True
        u = run._r.xpath('./w:rPr/w:u/@w:val')
        if u and u[0] not in ('none', 'false', '0'):
            is_underline = True
    except Exception:
        pass

    return is_red, is_underline


def _sanitize_math_symbols(math_latex: str) -> str:
    """Chuẩn hóa các ký tự toán học Unicode và cú pháp hệ phương trình sang chuẩn LaTeX KaTeX."""
    if not math_latex:
        return ""
    # Dọn dẹp mã HTML lỗi KaTeX nếu bị rò rỉ vào text
    math_latex = re.sub(r'<span[^>]*class="katex-error"[^>]*>([\s\S]*?)</span>', r'\1', math_latex)
    math_latex = re.sub(r'style="color:\s*#cc0000"[^>]*>', '', math_latex)

    # Thay thế các ký hiệu Unicode bằng lệnh LaTeX tương đương
    replacements = [
        ("−", "-"),
        ("′", "'"),
        ("≠", "\\neq "),
        ("≤", "\\le "),
        ("≥", "\\ge "),
        ("×", "\\times "),
        ("⋅", "\\cdot "),
        ("·", "\\cdot "),
        ("…", "\\ldots "),
        ("±", "\\pm "),
        ("∞", "\\infty "),
        ("÷", "\\div "),
        ("∠", "\\angle "),
        ("⊥", "\\perp "),
        ("∥", "\\parallel "),
        ("≈", "\\approx "),
        ("∈", "\\in "),
        ("∉", "\\notin "),
        ("⊂", "\\subset "),
        ("⊃", "\\supset "),
        ("∪", "\\cup "),
        ("∩", "\\cap "),
        ("∅", "\\emptyset "),
        ("ℕ*", "\\mathbb{N}^*"),
        ("ℕ", "\\mathbb{N}"),
        ("ℤ", "\\mathbb{Z}"),
        ("ℚ", "\\mathbb{Q}"),
        ("ℝ", "\\mathbb{R}"),
        ("∣", "\\mid "),
        ("∆", "\\Delta "),
        ("Δ", "\\Delta "),
        ("π", "\\pi "),
        ("α", "\\alpha "),
        ("β", "\\beta "),
        ("γ", "\\gamma "),
        ("λ", "\\lambda "),
        ("θ", "\\theta "),
        ("ω", "\\omega "),
        ("Ω", "\\Omega "),
        ("Ω", "\\Omega "),
        ("μ", "\\mu "),
        ("µ", "\\mu "),
        ("°C", "^\\circ\\text{C}"),
        ("℃", "^\\circ\\text{C}"),
        ("°", "^\\circ "),
        ("→", "\\rightarrow "),
        ("⇌", "\\rightleftharpoons "),
        ("⇄", "\\rightleftharpoons "),
        ("↔", "\\leftrightarrow "),
        ("⇒", "\\Rightarrow "),
        ("⇔", "\\Leftrightarrow "),
        ("↑", "\\uparrow "),
        ("↓", "\\downarrow "),
        ("ρ", "\\rho "),
        ("η", "\\eta "),
        ("σ", "\\sigma "),
        ("τ", "\\tau "),
        ("φ", "\\varphi "),
        ("Φ", "\\Phi "),
    ]
    # 0. Chuẩn hóa ký hiệu hình học: vuông góc ⟂ (U+27C2) và ⊥ (U+22A5), song song ∥, góc ∠
    math_latex = math_latex.replace('⟂', ' \\perp ').replace('⊥', ' \\perp ').replace('∥', ' \\parallel ').replace('∠', ' \\angle ')

    # Tự động chuyển đổi dạng vectơ viết kèm mũi tên trong công thức Toán
    # 1. Vectơ 2-3 điểm (hỗ trợ cả dấu phẩy trên ' hoặc ′ như AA', A'B', AC', A'C, SA'):
    math_latex = re.sub(r"([A-Z]['\u2032]?[A-Z]['\u2032]?)\s*(?:\\rightarrow|→)", r'\\overrightarrow{\1}', math_latex)
    # 2. Vectơ 1 chữ cái hoặc có chỉ số dưới (a, b, u, v, n, 0, u_1, a', b'):
    math_latex = re.sub(r"([a-zA-Z0]['\u2032]?(?:_\d+)?)\s*(?:\\rightarrow|→)(?!\s*(?:[+-]?\d|[+-]?\\infty|x_0))", r'\\vec{\1}', math_latex)

    for orig, rep in replacements:
        math_latex = math_latex.replace(orig, rep)
    
    # Dọn dẹp lỗi ngoặc nhọn mồ côi: 200{ m^{2} -> 200 m^{2}
    math_latex = re.sub(r'(?<=\d)\s*\{\s*([a-zA-Z])', r' \1', math_latex)

    # Dọn dẹp lỗi ngoặc nhọn mồ côi trước ngoặc đơn đơn vị: { (m^{2}) -> (m^{2})
    math_latex = re.sub(r'\{(\s*\([^\)]+\))\}?', r'\1', math_latex)
    math_latex = re.sub(r'\{(\s*\([a-zA-Z0-9_\^\{\}\s+-]+\))\}?', r'\1', math_latex)

    # Chuẩn hóa biến có dấu phẩy trên: {a}^{'} -> a', {x}_{0} -> x_0
    math_latex = re.sub(r"\{([a-zA-Z])\}\^\{'\}", r"\1'", math_latex)
    math_latex = re.sub(r"\{([a-zA-Z])\}\^\{′\}", r"\1'", math_latex)

    # Tự động sửa số mũ bị lỗi mất ngoặc mở do Word OMML: 3}^{5} -> 3^{5}, {3}^{3} -> 3^{3}
    math_latex = re.sub(r"\{?([a-zA-Z0-9]+)\}\^\{?([a-zA-Z0-9_+-]+)\}?", r"\1^{\2}", math_latex)

    # Tự động sửa tập hợp ở các phương án bị mất ngoặc mở: $1;2;3}$ -> $\{1; 2; 3\}$ hay $T,O,A,N}$ -> $\{T, O, A, N\}$
    def fix_set_option(m):
        inner = m.group(1).strip()
        inner_formatted = re.sub(r'\s*([;,])\s*', r'\1 ', inner)
        return f"$\\left\\{{ {inner_formatted} \\right\\}}$"

    math_latex = re.sub(r"^\s*\$?\s*(?<!\\\{)(?<!\{)([a-zA-Z0-9_+\-,\s;]+)\}\s*\$?\s*$", fix_set_option, math_latex)

    # Tự động sửa tập hợp trong công thức: $A = {x \in N ...}$ hay $B = {0; 2; 4; ...}$ -> $A = \{ x \in N ... \}$
    # Vì trong LaTeX KaTeX, { ... } trong math mode bị ẩn. Muốn hiển thị ngoặc nhọn tập hợp phải là \{ ... \}
    def fix_set_in_math(m):
        prefix = m.group(1)
        content = m.group(2).strip()
        if any(k in content for k in ['\\in', '\\notin', '\\mid', ';', '\\ldots']):
            content = re.sub(r"^\\left\\\{\s*", "", content)
            content = re.sub(r"\s*\\right\\\}$", "", content)
            content = re.sub(r"^\\\{\s*", "", content)
            content = re.sub(r"\s*\\\}$", "", content)
            return f"{prefix}\\left\\{{ {content} \\right\\}}"
        return m.group(0)

    math_latex = re.sub(r"([A-Za-z]\s*=\s*)\{([\s\S]+?)\}(?=\s*(?:\$|$))", fix_set_in_math, math_latex)

    # 1. Tự động nhận diện và chuyển đổi mọi dạng hệ phương trình dấu ngoặc nhọn:
    #   ${x+y=3 \\ x-y=1$    (thiếu } đóng)
    #   ${x+y=3 \\ x-y=1}$   (chuẩn có $)
    #   {x+y=3 \\ x-y=1}     (không có $)
    #   {x+y=3 \\ x-y=1}$    (thiếu $ mở)
    def repl_sys(match):
        body = match.group(1).strip()
        inner = re.sub(r'(?<!\\)\n+', r' \\\\ ', body)
        inner = inner.strip('{}')
        return f"$\\begin{{cases}} {inner} \\end{{cases}}$"

    math_latex = re.sub(
        r'\$?\s*\{\s*([^{}]*?(?:\\\\|\n|&)[^{}]*?)\s*(?:\}\$|\$\}|\}|\$)',
        repl_sys,
        math_latex
    )

    # 1b. Đảm bảo \begin{cases} ... \end{cases} luôn được bọc trong $...$
    math_latex = re.sub(
        r'([^$]|^)(\\begin\{cases\}[\s\S]*?\\end\{cases\})([^$]|$)',
        r'\1$\2$\3',
        math_latex
    )

    # 2. Chuẩn hóa hệ phương trình dạng \left\{ \begin{matrix} hoặc \begin{array} sang \begin{cases}
    math_latex = re.sub(r"\\left\\\{\s*\\begin\{(?:matrix|array)\}(?:\{[a-zA-Z]*\})?", r"\\begin{cases}", math_latex)
    math_latex = re.sub(r"\\end\{(?:matrix|array)\}(?:\s*\\right\.?)?", r"\\end{cases}", math_latex)

    # 3. Tự động đóng \begin{cases} nếu người dùng quên gõ \end{cases}
    cases_open = len(re.findall(r"\\begin\{cases\}", math_latex))
    cases_close = len(re.findall(r"\\end\{cases\}", math_latex))
    if cases_open > cases_close:
        missing = cases_open - cases_close
        if math_latex.endswith("$"):
            math_latex = math_latex[:-1] + (" \\end{cases}" * missing) + "$"
        else:
            math_latex = math_latex + (" \\end{cases}" * missing)

    # 4. Nếu \begin{cases} bên trong KHÔNG có dấu \\ hoặc &, nó không phải hệ phương trình, mở ngoặc trả về biểu thức gốc
    math_latex = re.sub(r"\\begin\{cases\}\s*([^&\\\n]+?)\s*\\end\{cases\}", r"\1", math_latex)

    # 5. Dọn dẹp lỗi ngoặc nhọn thừa do tách Word OMML: x}_{0} -> x_{0}, {x}_{0} -> x_{0}
    math_latex = re.sub(r"\{?([a-zA-Z0-9]+)\}_", r"\1_", math_latex)

    # 6. Làm sạch ký hiệu toạ độ Word OMML: ((x)_{0};(y)_{0}) -> (x_0; y_0)
    math_latex = re.sub(r"\(\(([a-zA-Z])\)_\{?(\d+)\}?;\s*\(([a-zA-Z])\)_\{?(\d+)\}?\)", r"(\1_\2; \3_\4)", math_latex)
    math_latex = re.sub(r"\(([a-zA-Z])\)_\{?(\d+)\}?", r"\1_\2", math_latex)

    # 7. Tự động đóng \left\{ nếu thiếu \right
    if "\\left\\{" in math_latex and "\\right" not in math_latex:
        if math_latex.endswith("$"):
            math_latex = math_latex[:-1] + " \\right.$"
        else:
            math_latex = math_latex + " \\right."

    # 7. Tự động đóng dấu $ nếu lẻ dấu $
    dollar_count = math_latex.count("$")
    if dollar_count % 2 != 0:
        math_latex = math_latex + "$"

    # 7b. Tự động dọn ngoặc nhọn mồ côi trước chữ cái / đơn vị (như 200{ m^{2} -> 200 m^{2})
    math_latex = re.sub(r'(?<=\d)\s*\{\s*([a-zA-Z])', r' \1', math_latex)

    # 7c. Tự động cân bằng ngoặc nhọn { và } nếu lệch
    open_braces = math_latex.count("{")
    close_braces = math_latex.count("}")
    if open_braces > close_braces:
        math_latex = re.sub(r'^\{\s*([a-zA-Z])', r'\1', math_latex)
        open_braces = math_latex.count("{")
    if open_braces > close_braces:
        if math_latex.endswith("$"):
            math_latex = math_latex[:-1] + ("}" * (open_braces - close_braces)) + "$"
        else:
            math_latex = math_latex + ("}" * (open_braces - close_braces))
    elif close_braces > open_braces:
        if math_latex.startswith("$"):
            math_latex = "$" + ("{" * (close_braces - open_braces)) + math_latex[1:]
        else:
            math_latex = ("{" * (close_braces - open_braces)) + math_latex

    # 8. Bỏ bao bọc $ $ không cần thiết cho số nguyên / số thập phân đơn giản (VD: $1$ -> 1, $-1$ -> -1)
    math_latex = re.sub(r"^\s*\$([+-]?\d+(?:[\.,]\d+)?)\$\s*$", r"\1", math_latex)

    return math_latex.strip()


def _omml_node_to_latex(node) -> str:
    """Chuyển đổi một node Word Office Math (OMML) sang cú pháp LaTeX chuẩn KaTeX."""
    tag = node.tag.split("}")[-1]
    if tag == "t":
        return node.text or ""
    elif tag == "f":  # Phân số \frac{a}{b}
        num = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="num"]') or []))
        den = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="den"]') or []))
        return f"\\frac{{{num}}}{{{den}}}"
    elif tag == "rad":  # Căn: \sqrt[n]{x}
        deg = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="deg"]') or []))
        base = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        if deg.strip():
            return f"\\sqrt[{deg}]{{{base}}}"
        return f"\\sqrt{{{base}}}"
    elif tag == "sSup":  # Số mũ: x^y
        base = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        sup = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="sup"]') or []))
        return f"{{{base}}}^{{{sup}}}"
    elif tag == "sSub":  # Chỉ số dưới: x_1
        base = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        sub = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="sub"]') or []))
        return f"{{{base}}}_{{{sub}}}"
    elif tag == "sSubSup":  # Cả trên và dưới
        base = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        sub = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="sub"]') or []))
        sup = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="sup"]') or []))
        return f"{{{base}}}_{{{sub}}}^{{{sup}}}"
    elif tag == "eqArr":  # Mảng phương trình (hệ phương trình trong Word OMML)
        rows = []
        for e in node.xpath('./*[local-name()="e"]'):
            row_txt = "".join(_omml_node_to_latex(c) for c in e).strip()
            if row_txt:
                rows.append(row_txt)
        return " \\\\ ".join(rows)
    elif tag == "m":  # Ma trận
        mr_list = node.xpath('./*[local-name()="mr"]')
        rows = []
        for mr in mr_list:
            cells = ["".join(_omml_node_to_latex(c) for c in e).strip() for e in mr.xpath('./*[local-name()="e"]')]
            rows.append(" & ".join(cells))
        return " \\\\ ".join(rows)
    elif tag == "d":  # Dấu ngoặc (delimiters)
        beg_list = node.xpath('./*[local-name()="dPr"]/*[local-name()="begChr"]/@*[local-name()="val"]')
        end_list = node.xpath('./*[local-name()="dPr"]/*[local-name()="endChr"]/@*[local-name()="val"]')
        
        beg = beg_list[0] if beg_list else "("
        end = end_list[0] if end_list else ")"

        # Lấy nội dung các phần tử con bên trong delimiter
        e_elements = node.xpath('./*[local-name()="e"]')
        content_parts = []
        for e in e_elements:
            t = "".join(_omml_node_to_latex(c) for c in e).strip()
            if t:
                content_parts.append(t)
        content = " \\\\ ".join(content_parts)

        # Xử lý trường hợp hệ phương trình: begChr là '{' và endChr rỗng
        if beg == "{" and (not end or end == ""):
            return f"\\begin{{cases}} {content} \\end{{cases}}"
        elif beg == "{" and end == "}":
            return f"\\left\\{{ {content} \\right\\}}"
        elif beg == "[" and end == "]":
            return f"\\left[ {content} \\right]"
        elif beg == "(" and end == ")":
            return f"\\left( {content} \\right)"
        elif beg == "|" and end == "|":
            return f"\\left| {content} \\right|"
        elif not end:
            return f"\\left{beg} {content} \\right."
        else:
            return f"\\left{beg} {content} \\right{end}"
    elif tag == "groupChr":  # Dấu vectơ hoặc gạch ngang trên đầu: \vec{u}
        e = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        return f"\\vec{{{e}}}"
    elif tag == "acc":  # Dấu mũ, dấu vectơ trong Word OMML
        chr_val = ""
        acc_pr = node.xpath('./*[local-name()="accPr"]/*[local-name()="chr"]/@*[local-name()="val"]')
        if acc_pr:
            chr_val = acc_pr[0]
        e = "".join(_omml_node_to_latex(c) for c in (node.xpath('./*[local-name()="e"]') or []))
        if chr_val in ["→", "\u20d7", "\u2192", "\u21c0", "\u20d6"]:
            return f"\\vec{{{e}}}"
        elif chr_val in ["^", "\u0302", "\u02c6", "\u2303"]:
            return f"\\widehat{{{e}}}"
        elif chr_val in ["¯", "\u0304", "\u00af", "_", "-"]:
            return f"\\overline{{{e}}}"
        elif chr_val in [".", "\u0307"]:
            return f"\\dot{{{e}}}"
        else:
            return f"\\vec{{{e}}}"
    else:
        parts = [_omml_node_to_latex(c) for c in node]
        if len(node) == 0 and node.text:
            return node.text
        return "".join(parts)


_OMML_TRANSFORM = None
try:
    from lxml import etree
    _xsl_candidates = [
        Path(__file__).parent.parent / "resources" / "MML2OMML.XSL",
        Path(r"C:\Program Files\Microsoft Office\root\Office16\MML2OMML.XSL"),
        Path(r"C:\Program Files (x86)\Microsoft Office\root\Office16\MML2OMML.XSL"),
    ]
    for _p in _xsl_candidates:
        if _p.exists():
            _xslt_tree = etree.parse(str(_p))
            _OMML_TRANSFORM = etree.XSLT(_xslt_tree)
            break
except Exception as _e:
    logger.warning(f"Không thể khởi tạo bộ chuyển đổi MathML sang Word OMML: {_e}")


def _latex_to_omml_element(latex_str: str, is_red: bool = False):
    """Chuyển đổi công thức LaTeX sang phần tử XML Word OMML (Office Math) để Word hiển thị công thức chuẩn đẹp."""
    if not _OMML_TRANSFORM:
        return None
    try:
        from lxml import etree
        import latex2mathml.converter
        clean_latex = latex_str.strip()
        mathml = latex2mathml.converter.convert(clean_latex)
        tree = etree.fromstring(mathml.encode("utf-8"))
        omml = _OMML_TRANSFORM(tree).getroot()
        if is_red:
            w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            for r_elem in omml.xpath('.//*[local-name()="r"]'):
                rPr = etree.Element(f"{{{w_ns}}}rPr")
                color = etree.Element(f"{{{w_ns}}}color", attrib={f"{{{w_ns}}}val": "FF0000"})
                b = etree.Element(f"{{{w_ns}}}b")
                rPr.append(color)
                rPr.append(b)
                r_elem.insert(0, rPr)
        return omml
    except Exception as e:
        logger.debug(f"Lỗi chuyển latex sang OMML: {latex_str} -> {e}")
        return None


def _append_text_and_math_to_docx_p(p, text: str, is_red: bool = False, bold: bool = False):
    """
    Tách đoạn văn bản chứa công thức $...$ và chèn công thức Word Equation (OMML) trực tiếp vào đoạn văn.
    Nhờ đó khi mở file Word (.docx), công thức hiển thị dạng toán học chuẩn như sách giáo khoa (phân số gạch ngang, căn bậc hai, logarit...).
    """
    if not text:
        return
    from docx.shared import RGBColor
    clean_text = str(text).replace("\\[", "$").replace("\\]", "$").replace("\\(", "$").replace("\\)", "$")
    tokens = re.split(r'(\$[^$]+?\$)', clean_text)
    for tok in tokens:
        if not tok:
            continue
        if tok.startswith('$') and tok.endswith('$') and len(tok) >= 2:
            inner_math = tok[1:-1].strip()
            omml = _latex_to_omml_element(inner_math, is_red=is_red)
            if omml is not None:
                p._element.append(omml)
            else:
                r = p.add_run(tok)
                r.bold = bold
                if is_red:
                    r.font.color.rgb = RGBColor(255, 0, 0)
        else:
            r = p.add_run(tok)
            r.bold = bold
            if is_red:
                r.font.color.rgb = RGBColor(255, 0, 0)


def _add_image_to_docx(doc, img_src: str):
    """Chèn hình ảnh minh họa (Base64 hoặc URL static cục bộ) vào tài liệu Word docx."""
    if not img_src:
        return
    import io, base64
    from pathlib import Path
    from docx.shared import Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    try:
        img_bytes = None
        clean_src = str(img_src).strip()
        if clean_src.startswith("data:image/"):
            parts = clean_src.split(",", 1)
            if len(parts) == 2:
                img_bytes = base64.b64decode(parts[1])
        elif clean_src.startswith("/static/"):
            rel_path = clean_src.lstrip("/")
            local_path = Path(__file__).parent.parent / rel_path
            if local_path.exists():
                img_bytes = local_path.read_bytes()
        
        if img_bytes:
            p_img = doc.add_paragraph()
            p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p_img.add_run()
            run.add_picture(io.BytesIO(img_bytes), width=Inches(3.8))
    except Exception as e:
        logger.warning(f"Lỗi chèn ảnh vào docx: {e}")


def generate_exam_docx_bytes(exam_data: dict):
    """
    Tạo file Word (.docx) hoàn chỉnh chuẩn cấu trúc đề thi Bộ GD&ĐT 2026:
    - Tiêu đề Sở/Trường, Tên đề, Môn học, Khối lớp, Thời gian làm bài.
    - Phần I: Trắc nghiệm nhiều lựa chọn (đáp án đúng tô màu đỏ).
    - Phần II: Trắc nghiệm Đúng/Sai (ý đúng tô màu đỏ, ý sai màu đen).
    - Phần III: Trắc nghiệm trả lời ngắn (kèm đáp án số).
    - Phần IV: Tự luận (nếu có).
    - Công thức toán học chuyển thành Word Equation (OMML).
    - Tự động nhúng hình ảnh minh họa nếu câu hỏi có ảnh.
    """
    import io
    import docx
    from docx.shared import Pt, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    doc = docx.Document()

    # Thiết lập lề trang chuẩn văn bản
    for section in doc.sections:
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    title = exam_data.get("title", "ĐỀ KIỂM TRA ĐỊNH KỲ").strip().upper()
    subject = exam_data.get("subject", "Toán học").strip()
    grade = str(exam_data.get("grade", "12")).strip()
    duration = exam_data.get("duration_minutes", 50)
    dept_name = (exam_data.get("department_name") or "SỞ GD&ĐT TÂY NINH").strip().upper()
    school_name = (exam_data.get("school_name") or "TRƯỜNG THPT LONG CANG").strip().upper()

    # Tiêu đề trường / sở và tên đề
    p_head = doc.add_paragraph()
    p_head.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r1 = p_head.add_run(f"{dept_name} - {school_name}\n")
    r1.bold = True
    r1.font.size = Pt(12)

    r2 = p_head.add_run(f"{title}\n")
    r2.bold = True
    r2.font.size = Pt(14)

    r3 = p_head.add_run(f"Môn: {subject.upper()} - Lớp: {grade} (Thời gian làm bài: {duration} phút)\n")
    r3.italic = True
    r3.font.size = Pt(11)

    p_line = doc.add_paragraph("─" * 45)
    p_line.alignment = WD_ALIGN_PARAGRAPH.CENTER

    parts = exam_data.get("parts", {})

    # ================= PHẦN I =================
    p1_qs = parts.get("part1", {}).get("questions", [])
    if p1_qs:
        p1_name = parts.get("part1", {}).get("name") or "PHẦN I. Câu trắc nghiệm nhiều phương án lựa chọn"
        p1_inst = parts.get("part1", {}).get("instruction") or f"Thí sinh trả lời từ câu 1 đến câu {len(p1_qs)}. Mỗi câu hỏi thí sinh chỉ chọn một phương án."
        h1 = doc.add_heading(f"{p1_name} ({p1_inst})", level=2)
        if h1.runs:
            h1.runs[0].font.size = Pt(12)
            h1.runs[0].bold = True

        for idx, q in enumerate(p1_qs, 1):
            p_q = doc.add_paragraph()
            r_num = p_q.add_run(f"Câu {idx}: ")
            r_num.bold = True
            _append_text_and_math_to_docx_p(p_q, q.get("text", ""))

            if q.get("image"):
                _add_image_to_docx(doc, q.get("image"))

            opts = q.get("options", {})
            correct_opt = str(q.get("answer") or q.get("correct") or "").strip().upper()

            if isinstance(opts, dict):
                for k in ["A", "B", "C", "D"]:
                    v = opts.get(k) or opts.get(k.lower())
                    if v is not None:
                        p_opt = doc.add_paragraph()
                        p_opt.paragraph_format.left_indent = Inches(0.25)
                        is_corr = (k == correct_opt)
                        r_k = p_opt.add_run(f"{k}. ")
                        r_k.bold = True
                        if is_corr:
                            r_k.font.color.rgb = RGBColor(255, 0, 0)
                        _append_text_and_math_to_docx_p(p_opt, str(v), is_red=is_corr, bold=is_corr)
            elif isinstance(opts, list):
                for opt_idx, opt_val in enumerate(opts):
                    k = chr(ord('A') + opt_idx)
                    p_opt = doc.add_paragraph()
                    p_opt.paragraph_format.left_indent = Inches(0.25)
                    is_corr = (k == correct_opt)
                    r_k = p_opt.add_run(f"{k}. ")
                    r_k.bold = True
                    if is_corr:
                        r_k.font.color.rgb = RGBColor(255, 0, 0)
                    _append_text_and_math_to_docx_p(p_opt, str(opt_val), is_red=is_corr, bold=is_corr)

    # ================= PHẦN II =================
    p2_qs = parts.get("part2", {}).get("questions", [])
    if p2_qs:
        p2_name = parts.get("part2", {}).get("name") or "PHẦN II. Câu trắc nghiệm đúng sai"
        p2_inst = parts.get("part2", {}).get("instruction") or f"Thí sinh trả lời từ câu 1 đến câu {len(p2_qs)}. Trong mỗi ý a), b), c), d) ở mỗi câu, thí sinh chọn đúng hoặc sai."
        h2 = doc.add_heading(f"{p2_name} ({p2_inst})", level=2)
        if h2.runs:
            h2.runs[0].font.size = Pt(12)
            h2.runs[0].bold = True

        for idx, q in enumerate(p2_qs, 1):
            p_q = doc.add_paragraph()
            r_num = p_q.add_run(f"Câu {idx}: ")
            r_num.bold = True
            _append_text_and_math_to_docx_p(p_q, q.get("text", ""))

            if q.get("image"):
                _add_image_to_docx(doc, q.get("image"))

            items = q.get("items", {})
            if isinstance(items, dict):
                for k in ["a", "b", "c", "d"]:
                    v = items.get(k) or items.get(k.upper())
                    if v is not None:
                        if isinstance(v, dict):
                            item_text = v.get("text", "")
                            is_true = bool(v.get("answer") is True or v.get("correct") is True)
                        else:
                            item_text = str(v)
                            is_true = False
                        p_sub = doc.add_paragraph()
                        p_sub.paragraph_format.left_indent = Inches(0.25)
                        r_lbl = p_sub.add_run(f"{k}) ")
                        r_lbl.bold = True
                        if is_true:
                            r_lbl.font.color.rgb = RGBColor(255, 0, 0)
                        _append_text_and_math_to_docx_p(p_sub, item_text, is_red=is_true, bold=is_true)
            elif isinstance(items, list):
                for it in items:
                    k = str(it.get("key", "")).lower()
                    item_text = it.get("text", "")
                    is_true = bool(it.get("answer") is True or it.get("correct") is True)
                    p_sub = doc.add_paragraph()
                    p_sub.paragraph_format.left_indent = Inches(0.25)
                    r_lbl = p_sub.add_run(f"{k}) ")
                    r_lbl.bold = True
                    if is_true:
                        r_lbl.font.color.rgb = RGBColor(255, 0, 0)
                    _append_text_and_math_to_docx_p(p_sub, item_text, is_red=is_true, bold=is_true)

    # ================= PHẦN III =================
    p3_qs = parts.get("part3", {}).get("questions", [])
    if p3_qs:
        p3_name = parts.get("part3", {}).get("name") or "PHẦN III. Câu trắc nghiệm trả lời ngắn"
        p3_inst = parts.get("part3", {}).get("instruction") or f"Thí sinh trả lời từ câu 1 đến câu {len(p3_qs)}. Điền kết quả ngắn."
        h3 = doc.add_heading(f"{p3_name} ({p3_inst})", level=2)
        if h3.runs:
            h3.runs[0].font.size = Pt(12)
            h3.runs[0].bold = True

        for idx, q in enumerate(p3_qs, 1):
            p_q = doc.add_paragraph()
            r_num = p_q.add_run(f"Câu {idx}: ")
            r_num.bold = True
            _append_text_and_math_to_docx_p(p_q, q.get("text", ""))

            if q.get("image"):
                _add_image_to_docx(doc, q.get("image"))

            ans_str = str(q.get("answer") or q.get("correct") or "").strip()
            if ans_str:
                p_ans = doc.add_paragraph()
                p_ans.paragraph_format.left_indent = Inches(0.25)
                r_ans_lbl = p_ans.add_run("Đáp án: ")
                r_ans_lbl.bold = True
                _append_text_and_math_to_docx_p(p_ans, ans_str, bold=True)

    # ================= PHẦN IV =================
    p4_qs = parts.get("part4", {}).get("questions", [])
    if p4_qs:
        p4_name = parts.get("part4", {}).get("name") or "PHẦN IV. Tự luận"
        p4_inst = parts.get("part4", {}).get("instruction") or "Thí sinh trình bày chi tiết các bước giải."
        h4 = doc.add_heading(f"{p4_name} ({p4_inst})", level=2)
        if h4.runs:
            h4.runs[0].font.size = Pt(12)
            h4.runs[0].bold = True

        for idx, q in enumerate(p4_qs, 1):
            p_q = doc.add_paragraph()
            r_num = p_q.add_run(f"Câu {idx}: ")
            r_num.bold = True
            _append_text_and_math_to_docx_p(p_q, q.get("text", ""))

            if q.get("image"):
                _add_image_to_docx(doc, q.get("image"))

            guide = q.get("guide") or q.get("solution") or q.get("rubric")
            if guide and isinstance(guide, str):
                p_g = doc.add_paragraph()
                p_g.paragraph_format.left_indent = Inches(0.25)
                r_g = p_g.add_run("Hướng dẫn chấm / Lời giải tham khảo: ")
                r_g.bold = True
                r_g.italic = True
                _append_text_and_math_to_docx_p(p_g, guide)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


def _extract_images_from_docx(doc, exam_id: str) -> dict:
    """Trích xuất tất cả ảnh nhúng trong tài liệu Word docx và lưu vào static/uploads/."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    images_map = {}
    try:
        for r_id, rel in doc.part.rels.items():
            if "image" in getattr(rel, "target_ref", ""):
                img_part = rel.target_part
                content_type = getattr(img_part, "content_type", "")
                ext = ".png"
                if "jpeg" in content_type or "jpg" in content_type:
                    ext = ".jpg"
                elif "gif" in content_type:
                    ext = ".gif"
                elif "svg" in content_type:
                    ext = ".svg"
                
                filename = f"docx_{exam_id}_{uuid.uuid4().hex[:6]}{ext}"
                filepath = UPLOADS_DIR / filename
                filepath.write_bytes(img_part.blob)
                # Nhúng trực tiếp Base64 Data URI vào map để lưu vĩnh viễn trong file JSON
                images_map[r_id] = store_exam_image(img_part.blob, ext)
    except Exception as e:
        logger.warning(f"Lỗi trích xuất ảnh docx: {e}")
    return images_map


def _extract_element_runs_and_math(elem, p, images_map: dict = None) -> List[str]:
    """Trích xuất một phần tử đoạn văn Word gồm cả chữ thường, hình ảnh và công thức toán OMML."""
    import docx
    parts = []
    images_map = images_map or {}
    for child in elem:
        tag = child.tag.split("}")[-1]
        if tag == "r":
            # Kiểm tra xem run có chứa hình vẽ drawing hay pict không
            for drawing in child.xpath('.//*[local-name()="drawing"]'):
                for blip in drawing.xpath('.//*[local-name()="blip"]'):
                    r_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                    if r_id and r_id in images_map:
                        parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
            for pict in child.xpath('.//*[local-name()="pict"]'):
                for img_data in pict.xpath('.//*[local-name()="imagedata"]'):
                    r_id = img_data.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                    if r_id and r_id in images_map:
                        parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
            # Trích xuất ảnh đối tượng OLE / MathType nhúng trong run
            for obj in child.xpath('.//*[local-name()="object"]'):
                for blip in obj.xpath('.//*[local-name()="blip"]'):
                    r_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                    if r_id and r_id in images_map:
                        parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
                for img_data in obj.xpath('.//*[local-name()="imagedata"]'):
                    r_id = img_data.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                    if r_id and r_id in images_map:
                        parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")

            # Hỗ trợ thụt đầu dòng dạng tab cho mã nguồn Python
            if child.xpath('.//*[local-name()="tab"]'):
                parts.append("    ")
            r = docx.text.run.Run(child, p)
            txt = r.text
            if not txt:
                continue

            # Xử lý chỉ số dưới (Subscript) và chỉ số trên (Superscript) trong môn Lý, Hóa (H2O, Fe3+, 10^5...)
            is_sub = getattr(r.font, "subscript", False) or bool(child.xpath('.//*[local-name()="vertAlign"][@*[local-name()="val"]="subscript"]'))
            is_sup = getattr(r.font, "superscript", False) or bool(child.xpath('.//*[local-name()="vertAlign"][@*[local-name()="val"]="superscript"]'))
            if is_sub:
                txt = f"<sub>{txt}</sub>"
            elif is_sup:
                txt = f"<sup>{txt}</sup>"

            r_red, r_u = _is_run_red_or_marked(r)
            if r_red:
                parts.append(f"{{{{RED}}}}{txt}{{{{/RED}}}}")
            elif r_u:
                parts.append(f"{{{{UNDERLINE}}}}{txt}{{{{/UNDERLINE}}}}")
            else:
                parts.append(txt)
        elif tag == "drawing":
            for blip in child.xpath('.//*[local-name()="blip"]'):
                r_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                if r_id and r_id in images_map:
                    parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
        elif tag == "pict":
            for img_data in child.xpath('.//*[local-name()="imagedata"]'):
                r_id = img_data.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                if r_id and r_id in images_map:
                    parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
        elif tag == "object":
            # Xử lý các đối tượng nhúng OLE như MathType Equation, Visio, ChemDraw...
            for blip in child.xpath('.//*[local-name()="blip"]'):
                r_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                if r_id and r_id in images_map:
                    parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
            for img_data in child.xpath('.//*[local-name()="imagedata"]'):
                r_id = img_data.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                if r_id and r_id in images_map:
                    parts.append(f"\n[IMAGE: {images_map[r_id]}]\n")
        elif tag in ("oMath", "oMathPara"):
            raw_math = _omml_node_to_latex(child).strip()
            math_latex = _sanitize_math_symbols(raw_math)
            if math_latex:
                parts.append(f" ${math_latex}$ ")
        elif tag == "hyperlink":
            parts.extend(_extract_element_runs_and_math(child, p, images_map))
    return parts


def _extract_docx_paragraphs_with_format(doc, images_map: dict = None) -> List[str]:
    """
    Trích xuất văn bản từ file Word bảo toàn thứ tự tự nhiên của các đoạn văn, hình ảnh và bảng biểu (tables),
    đồng thời giữ thông tin chữ in đỏ, gạch chân và chuyển đổi công thức toán OMML sang LaTeX chuẩn.
    Hỗ trợ hiển thị bảng biến thiên và bảng số liệu môn Lý, Hóa thành bảng HTML sạch đẹp.
    """
    import docx
    paragraphs = []
    images_map = images_map or {}

    # Duyệt qua các phần tử con của body theo đúng thứ tự xuất hiện trong tài liệu
    for child in doc.element.body:
        tag = child.tag.split("}")[-1]
        if tag == "p":
            p = docx.text.paragraph.Paragraph(child, doc)
            annotated_runs = _extract_element_runs_and_math(child, p, images_map)
            raw_line = "".join(annotated_runs)
            if raw_line.strip():
                paragraphs.append(raw_line.rstrip())
        elif tag == "tbl":
            table = docx.table.Table(child, doc)
            
            # Kiểm tra xem bảng này có phải là bảng chứa các phương án trắc nghiệm A, B, C, D không
            is_option_table = False
            for row in table.rows:
                for cell in row.cells:
                    cell_clean = re.sub(r'^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*', '', cell.text.strip())
                    if re.match(r'^(?:[\(\[])?[A-Da-d][\.\)\:\/\-\]\)]\s*', cell_clean):
                        is_option_table = True
                        break
                if is_option_table:
                    break

            if is_option_table:
                # Nếu là bảng chứa phương án A, B, C, D, xuất ra các dòng văn bản cách nhau để parser nhận diện chính xác
                for row in table.rows:
                    row_parts = []
                    for cell in row.cells:
                        cell_parts = []
                        for p in cell.paragraphs:
                            cell_runs = _extract_element_runs_and_math(p._element, p, images_map)
                            t = "".join(cell_runs).strip()
                            if t:
                                cell_parts.append(t)
                        cell_text = " ".join(cell_parts).strip()
                        if cell_text:
                            row_parts.append(cell_text)
                    if row_parts:
                        paragraphs.append("    ".join(row_parts))
            else:
                # Nếu là bảng số liệu, bảng biến thiên thật sự, xuất ra bảng HTML có khung kẻ viền
                table_html_rows = []
                for row in table.rows:
                    cell_htmls = []
                    for cell in row.cells:
                        cell_parts = []
                        for p in cell.paragraphs:
                            cell_runs = _extract_element_runs_and_math(p._element, p, images_map)
                            t = "".join(cell_runs).strip()
                            if t:
                                cell_parts.append(t)
                        cell_text = " ".join(cell_parts).strip()
                        cell_htmls.append(f'<td class="border border-gray-400 px-3 py-1 text-center font-medium">{cell_text}</td>')
                    if cell_htmls:
                        table_html_rows.append(f'<tr>{"".join(cell_htmls)}</tr>')
                if table_html_rows:
                    table_html = (
                        f'<div class="overflow-x-auto my-3 text-center">'
                        f'<table class="inline-table border-collapse border border-gray-400 text-sm bg-white shadow-xs rounded">'
                        f'<tbody>{"".join(table_html_rows)}</tbody>'
                        f'</table></div>'
                    )
                    paragraphs.append(table_html)

    return paragraphs


def _extract_pdf_pages_with_inline_images(content_bytes: bytes, exam_id: str) -> str:
    """Trích xuất nội dung văn bản kèm hình ảnh đồ thị, bảng biến thiên từ PDF theo đúng tọa độ Y."""
    try:
        import fitz
    except ImportError:
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(content_bytes))
        return "\n\n".join([page.extract_text() or "" for page in reader.pages])
    try:
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    doc = fitz.open(stream=content_bytes, filetype="pdf")
    all_lines = []
    
    for pno, page in enumerate(doc):
        elements = []
        blocks = page.get_text("blocks")
        for b in blocks:
            txt = b[4].strip()
            if txt:
                elements.append((b[1], "text", txt))
                
        images = page.get_images(full=True)
        saved_xrefs = set()
        for idx, img in enumerate(images):
            xref = img[0]
            if xref in saved_xrefs:
                continue
            saved_xrefs.add(xref)
            rects = page.get_image_rects(xref)
            y0 = rects[0].y0 if rects else 9999
            
            try:
                base_img = doc.extract_image(xref)
                ext = base_img.get("ext", "png")
                filename = f"pdf_{exam_id}_p{pno+1}_img{idx+1}.{ext}"
                filepath = UPLOADS_DIR / filename
                filepath.write_bytes(base_img["image"])
                # Nhúng trực tiếp Base64 Data URI để lưu vĩnh viễn trong file JSON
                url = convert_bytes_to_base64_data_uri(base_img["image"], ext)
                elements.append((y0, "image", f"\n[IMAGE: {url}]\n"))
            except Exception as e:
                logger.warning(f"Lỗi trích xuất ảnh PDF trang {pno+1}: {e}")
                
        elements.sort(key=lambda x: x[0])
        for el in elements:
            all_lines.append(el[2])
            
    return "\n".join(all_lines)


@router.post("/upload-file")
async def upload_exam_file(request: Request, file: UploadFile = File(...)):
    """
    Nhập đề thi từ file Word (.docx), PDF (.pdf), Text (.txt) hoặc JSON (.json).
    Tự động trích xuất văn bản, hình ảnh minh họa (đồ thị, bảng biến thiên, sơ đồ Lý/Hóa/Sinh) và lưu vào hệ thống.
    """
    filename = file.filename or ""
    ext = Path(filename).suffix.lower()
    
    if ext not in (".docx", ".pdf", ".txt", ".json"):
        raise HTTPException(400, "Định dạng file không hỗ trợ! Vui lòng tải file .docx, .pdf, .txt hoặc .json.")

    content_bytes = await file.read()
    raw_text = ""
    file_exam_id = uuid.uuid4().hex[:8]

    if ext == ".docx":
        try:
            import docx
            doc = docx.Document(io.BytesIO(content_bytes))
            images_map = _extract_images_from_docx(doc, file_exam_id)
            paragraphs = _extract_docx_paragraphs_with_format(doc, images_map=images_map)
            raw_text = "\n".join(paragraphs)
        except Exception as e:
            logger.error(f"Lỗi đọc file docx: {e}")
            raise HTTPException(400, f"Không thể đọc file Word: {e}")

    elif ext == ".pdf":
        try:
            raw_text = _extract_pdf_pages_with_inline_images(content_bytes, file_exam_id)
        except Exception as e:
            logger.error(f"Lỗi đọc file PDF: {e}")
            raise HTTPException(400, f"Không thể đọc file PDF: {e}")

    elif ext == ".json":
        try:
            data = json.loads(content_bytes.decode("utf-8"))
            if not data.get("title"):
                data["title"] = Path(filename).stem
            if not data.get("id"):
                data["id"] = f"exam_{uuid.uuid4().hex[:8]}"
            heal_exam_data(data)
            from ..services.auth_service import get_current_user_from_request
            current_user = get_current_user_from_request(request)
            if current_user and not data.get("created_by"):
                data["created_by"] = current_user.get("username", "")
            save_exam_record(data); invalidate_exam_list_cache()
            out_path = DATA_DIR / f"{data['id']}.json"
            out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return {
                "success": True,
                "message": f"Đã nhập thành công đề thi '{data['title']}' từ file JSON!",
                "exam_id": data["id"],
                "exam": data
            }
        except Exception as e:
            raise HTTPException(400, f"File JSON không hợp lệ: {e}")

    elif ext == ".txt":
        try:
            raw_text = content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raw_text = content_bytes.decode("cp1252", errors="replace")

    if not raw_text.strip():
        raise HTTPException(400, "Nội dung file rỗng hoặc không thể trích xuất văn bản!")

    # Chạy qua parser
    res = await parse_exam_text({"text": raw_text})
    parsed = res["parsed"]
    if not parsed["title"]:
        parsed["title"] = Path(filename).stem.replace("_", " ").upper()
    parsed["id"] = f"exam_{uuid.uuid4().hex[:8]}"

    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    if current_user:
        parsed["created_by"] = current_user.get("username", "")
        user_subject = (current_user.get("subject") or "").strip()
        is_super = bool(current_user.get("is_protected") or current_user.get("username", "").lower() == "admin")
        if user_subject:
            # Nếu đề chưa nhận diện được môn cụ thể hoặc người tải lên là giáo viên bộ môn chuyên trách
            if not parsed.get("subject") or not is_super:
                parsed["subject"] = user_subject

    if not parsed.get("subject"):
        parsed["subject"] = "Toán học"

    # Lưu vào hệ thống
    await save_exam(request, parsed)

    return {
        "success": True,
        "message": f"Đã nhập và tạo đề thi thành công từ file {filename} ({res['summary']['part1_count']} câu P1, {res['summary']['part2_count']} câu P2, {res['summary']['part3_count']} câu P3)!",
        "exam_id": parsed["id"],
        "exam": parsed,
        "summary": res["summary"]
    }


@router.post("/save")
async def save_exam(request: Request = None, exam_data: dict = None):
    """Lưu đề thi mới hoặc cập nhật đề thi hiện tại."""
    if exam_data is None and isinstance(request, dict):
        exam_data = request
        request = None
    elif exam_data is None and request is not None and hasattr(request, "json"):
        try:
            exam_data = await request.json()
        except Exception:
            pass

    if exam_data is None:
        raise HTTPException(400, "Dữ liệu đề thi không hợp lệ!")

    if not exam_data.get("title", "").strip():
        raise HTTPException(400, "Vui lòng nhập tiêu đề đề thi!")
    
    # Tự động chữa lành các lỗi bảng, ngoặc nhọn mồ côi nếu có
    heal_exam_data(exam_data)
    
    parts = exam_data.get("parts", {})
    p1_qs = parts.get("part1", {}).get("questions", [])
    p2_qs = parts.get("part2", {}).get("questions", [])
    p3_qs = parts.get("part3", {}).get("questions", [])
    p4_qs = parts.get("part4", {}).get("questions", [])

    total_qs = len(p1_qs) + len(p2_qs) + len(p3_qs) + len(p4_qs)
    if total_qs == 0:
        raise HTTPException(400, "Không nhận diện được câu hỏi nào trong đề thi! Vui lòng kiểm tra lại định dạng file (ví dụ: 'Câu 1:... A. ... B. ...').")

    # Xác định người dùng đang thực hiện
    current_user = None
    if request and hasattr(request, "cookies"):
        try:
            from ..services.auth_service import get_current_user_from_request
            current_user = get_current_user_from_request(request)
        except Exception:
            pass

    is_super_admin = bool(
        current_user and (current_user.get("is_protected") or current_user.get("username", "").lower() == "admin")
    )

    # Gán ID nếu chưa có và kiểm tra đề mới hay cập nhật đề cũ
    raw_id = exam_data.get("id")
    existing = None
    if raw_id:
        candidate = load_exam(raw_id, fallback_to_any=False)
        if candidate and candidate.get("id") == raw_id:
            existing = candidate

    is_new_exam = not raw_id or not existing
    if not raw_id or is_new_exam:
        if not raw_id:
            exam_data["id"] = f"exam_{uuid.uuid4().hex[:8]}"

    # KIỂM TRA QUYỀN SỞ HỮU KHI CẬP NHẬT ĐỀ CŨ:
    if existing and not is_super_admin:
        existing_owner = (existing.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower() if current_user else ""
        if existing_owner and existing_owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa đề thi của giáo viên khác!")

    # Xử lý trạng thái xuất bản (is_published):
    # - Khi thêm mới thì mặc định màu đỏ (Chưa xuất bản / False)
    # - Các đề cũ vẫn giữ y như vậy (mặc định True nếu chưa có cờ)
    if "is_published" in exam_data and exam_data["is_published"] is not None:
        exam_data["is_published"] = bool(exam_data["is_published"])
    elif is_new_exam:
        exam_data["is_published"] = False
    else:
        exam_data["is_published"] = bool(existing.get("is_published", True)) if existing else True

    # Stamp created_by chuẩn xác
    if not is_super_admin and current_user:
        exam_data["created_by"] = current_user.get("username", "")
    elif not exam_data.get("created_by"):
        exam_data["created_by"] = (existing.get("created_by") if existing else None) or (current_user.get("username") if current_user else "admin")

    # Đảm bảo môn học chuẩn xác:
    if not is_super_admin and current_user:
        user_subject = (current_user.get("subject") or "").strip()
        if user_subject and not exam_data.get("subject"):
            exam_data["subject"] = user_subject
    if not exam_data.get("subject"):
        exam_data["subject"] = (existing.get("subject") if existing else None) or "Toán học"

    # Đảm bảo Sở GD&ĐT và Trường học chuẩn xác (dùng để in đề thi / phiếu điểm)
    dept_val = (exam_data.get("department_name") or "").strip()
    if not dept_val:
        exam_data["department_name"] = (existing.get("department_name") if existing else None) or "Sở GD&ĐT Tây Ninh"
    else:
        exam_data["department_name"] = dept_val

    school_val = (exam_data.get("school_name") or "").strip()
    if not school_val:
        exam_data["school_name"] = (existing.get("school_name") if existing else None) or "Trường THPT Long Cang"
    else:
        exam_data["school_name"] = school_val

    # Tính toán thang điểm linh hoạt
    p1_count = len(p1_qs)
    p2_count = len(p2_qs)
    p3_count = len(p3_qs)
    p4_count = len(p4_qs)

    existing_scoring = exam_data.get("scoring")
    if existing_scoring and isinstance(existing_scoring, dict) and existing_scoring.get("custom_scoring"):
        # Giữ nguyên cấu hình điểm do người dùng tự chỉnh
        pass
    else:
        # ============================================================
        # THANG ĐIỂM CHUẨN GDPT 2025 (hoặc theo cấu hình tùy chỉnh)
        # - Phần I  TNKQ    : 0.25đ/câu
        # - Phần II Đ/S     : 1.0đ/câu (barem 0.1 - 0.25 - 0.5 - 1.0)
        # - Phần III + IV   : phần còn lại chia đều
        # ============================================================
        cfg = existing_scoring or {}  # Dùng cấu hình cũ nếu có các trường tùy chỉnh

        p1_per_q   = cfg.get("part1_per_question", 0.25)
        p2_per_q   = cfg.get("part2_per_question", 1.0)   # điểm tối đa mỗi câu Đ/S
        p2_rubric  = cfg.get("part2_rubric") or {
            "1_correct": round(p2_per_q * 0.10, 3),
            "2_correct": round(p2_per_q * 0.25, 3),
            "3_correct": round(p2_per_q * 0.50, 3),
            "4_correct": round(p2_per_q * 1.00, 3),
        }

        p1_total = round(p1_per_q * p1_count, 3)
        p2_total = round(p2_per_q * p2_count, 3)

        remaining = max(0.0, round(10.0 - p1_total - p2_total, 3))
        p34_count = p3_count + p4_count

        if p34_count > 0:
            p34_per_q  = round(remaining / p34_count, 4)
            p3_total   = round(p34_per_q * p3_count, 3)
            p4_total   = round(p34_per_q * p4_count, 3)
            p3_per_q   = p34_per_q if p3_count > 0 else 0.0
            p4_per_q   = p34_per_q if p4_count > 0 else 0.0
            diff = round(10.0 - (p1_total + p2_total + p3_total + p4_total), 2)
            if abs(diff) > 0:
                if p3_count > 0:
                    p3_total = round(p3_total + diff, 2)
                elif p4_count > 0:
                    p4_total = round(p4_total + diff, 2)
        else:
            p3_total = 0.0
            p4_total = 0.0
            p3_per_q = 0.0
            p4_per_q = 0.0

        exam_data["scoring"] = {
            "part1_total":        round(p1_total, 2),
            "part1_per_question": round(p1_per_q, 4),
            "part2_total":        round(p2_total, 2),
            "part2_per_question": round(p2_per_q, 4),
            "part2_rubric":       p2_rubric,
            "part3_total":        round(p3_total, 2),
            "part3_per_question": round(p3_per_q, 4),
            "part4_total":        round(p4_total, 2),
            "part4_per_question": round(p4_per_q, 4),
            "custom_scoring":     False,
        }

    # Đảm bảo cấu trúc đầy đủ cho các phần còn thiếu
    _ensure_part_structure(exam_data)

    if exam_data.get("is_online_exam") is None:
        exam_data["is_online_exam"] = False

    # Giữ nguyên cờ Ngân hàng đề thi (is_bank & bank_config) nếu sửa đề thi từ giao diện soạn đề
    if "is_bank" not in exam_data and existing and existing.get("is_bank") is not None:
        exam_data["is_bank"] = existing.get("is_bank")
    if "bank_config" not in exam_data and existing and existing.get("bank_config") is not None:
        exam_data["bank_config"] = existing.get("bank_config")

    # Giữ nguyên cấu hình giới hạn số lần làm bài nếu sửa đề thi từ giao diện soạn đề
    if "limit_attempts" not in exam_data and existing and existing.get("limit_attempts") is not None:
        exam_data["limit_attempts"] = existing.get("limit_attempts")
    if "max_attempts" not in exam_data and existing and existing.get("max_attempts") is not None:
        exam_data["max_attempts"] = existing.get("max_attempts")

    exam_id = exam_data["id"]
    save_exam_record(exam_data)
    invalidate_exam_list_cache()
    logger.info(f"Đã lưu đề thi vào CSDL và file: {exam_id} - {exam_data['title']} (Người tạo: {exam_data['created_by']}, Thi trực tuyến: {exam_data['is_online_exam']})")
    return {"success": True, "exam_id": exam_id, "message": f"Đã lưu đề thi '{exam_data['title']}' thành công!"}


@router.post("/toggle-online/{exam_id}")
async def toggle_exam_online_mode(exam_id: str, request: Request):
    """Bật/tắt chế độ thi trực tuyến (có giám sát chống gian lận) hoặc đề luyện tập tự do."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")

    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa đề thi của giáo viên khác!")

    current_val = bool(exam.get("is_online_exam", False))
    exam["is_online_exam"] = not current_val
    save_exam_record(exam)
    invalidate_exam_list_cache()
    status_str = "Thi trực tuyến (Có giám sát chống gian lận)" if exam["is_online_exam"] else "Đề luyện tập tự do"
    return {
        "success": True,
        "is_online_exam": exam["is_online_exam"],
        "message": f"Đã chuyển chế độ đề thi sang: {status_str}"
    }


@router.post("/toggle-publish/{exam_id}")
async def toggle_exam_publish_status(exam_id: str, request: Request):
    """Bật/tắt trạng thái xuất bản đề thi (Đỏ: Chưa xuất bản, ẩn khỏi học sinh / Xanh: Đã xuất bản, hiện trên trang làm đề)."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")

    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa đề thi của giáo viên khác!")

    current_val = is_exam_published(exam.get("is_published"))
    new_val = not current_val
    exam["is_published"] = new_val
    save_exam_record(exam)
    invalidate_exam_list_cache()
    status_str = "Đã xuất bản (Hiện trên trang thi học sinh)" if new_val else "Chưa xuất bản (Ẩn khỏi học sinh)"
    return {
        "success": True,
        "is_published": new_val,
        "message": f"Đã chuyển trạng thái đề thi sang: {status_str}"
    }


@router.post("/update-attempts/{exam_id}")
async def update_exam_attempts(exam_id: str, request: Request, payload: dict = Body(...)):
    """Cập nhật cấu hình giới hạn số lần làm bài của học sinh (limit_attempts, max_attempts)."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")

    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa đề thi của giáo viên khác!")

    limit = bool(payload.get("limit_attempts", False))
    max_att = max(1, int(payload.get("max_attempts") or 1)) if limit else 1

    exam["limit_attempts"] = limit
    exam["max_attempts"] = max_att
    save_exam_record(exam)
    invalidate_exam_list_cache()

    status_str = f"Giới hạn tối đa {max_att} lần / học sinh" if limit else "Làm bài tự do không giới hạn"
    return {
        "success": True,
        "limit_attempts": limit,
        "max_attempts": max_att,
        "message": f"Đã cập nhật cấu hình cho đề '{exam.get('title')}': {status_str}."
    }


@router.get("/export/json/{exam_id}")
async def export_exam_json(exam_id: str):
    """Tải đề thi về máy dưới dạng file JSON (để lưu trữ vĩnh viễn trên máy tính)."""
    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")
    heal_exam_data(exam)
    content = json.dumps(exam, ensure_ascii=False, indent=2)
    filename = f"{exam_id}.json"
    return Response(
        content=content.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@router.get("/export/docx/{exam_id}")
async def export_exam_docx(exam_id: str, request: Request):
    """Xuất đề thi ra file Word (.docx) chuẩn cấu trúc Bộ GD&ĐT 2026 với công thức toán học Word Equation và đáp án (Chỉ dành cho Super Admin)."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))
    if not is_super_admin:
        raise HTTPException(403, "Chức năng tải file Word của đề thi chỉ dành riêng cho Quản trị viên (Super Admin)!")

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")

    heal_exam_data(exam)
    docx_buf = generate_exam_docx_bytes(exam)

    import urllib.parse
    safe_title = re.sub(r'[\\/*?:"<>|]', "", exam.get("title", exam_id)).strip().replace(" ", "_")
    if not safe_title:
        safe_title = f"de_thi_{exam_id}"
    filename = f"{safe_title}.docx"
    encoded_filename = urllib.parse.quote(filename)

    return StreamingResponse(
        docx_buf,
        media_type="application/vnd.openxmlformats-officedoc.wordprocessingml.document",
        headers={
            "Content-Disposition": f"attachment; filename=\"{exam_id}.docx\"; filename*=UTF-8''{encoded_filename}"
        }
    )


@router.delete("/delete/{exam_id}")
async def delete_exam(exam_id: str, request: Request):
    """Xóa đề thi (xóa sạch cả trong SQLite database và file JSON trên đĩa)."""
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi cần xóa!")

    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền xóa đề thi của giáo viên khác!")

    if exam_id in ("sample_exam", "exam_toan_12_101"):
        raise HTTPException(400, "Không thể xóa đề thi mẫu chuẩn của hệ thống!")
    delete_exam_record(exam_id); invalidate_exam_list_cache()
    return {"success": True, "message": "Đã xóa đề thi thành công!"}


@router.post("/scoring/{exam_id}")
async def update_exam_scoring(exam_id: str, body: dict, request: Request):
    """
    Cập nhật cấu hình điểm tùy chỉnh cho đề thi.
    body: {
      part1_per_question: float,   # điểm mỗi câu TNKQ
      part2_per_question: float,   # điểm tối đa mỗi câu Đúng/Sai (rubric tỷ lệ giữ nguyên)
      part3_per_question: float,   # điểm mỗi câu Trả lời ngắn
      part4_per_question: float,   # điểm mỗi câu Tự luận
    }
    """
    from ..services.auth_service import get_current_user_from_request
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'))

    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(404, "Không tìm thấy đề thi!")

    if current_user and not is_super_admin:
        owner = (exam.get("created_by") or "").strip().lower()
        my_name = (current_user.get("username") or "").strip().lower()
        if owner and owner != my_name:
            raise HTTPException(403, "Bạn không có quyền chỉnh sửa điểm đề thi của giáo viên khác!")

    p1_qs = exam.get("parts", {}).get("part1", {}).get("questions", [])
    p2_qs = exam.get("parts", {}).get("part2", {}).get("questions", [])
    p3_qs = exam.get("parts", {}).get("part3", {}).get("questions", [])
    p4_qs = exam.get("parts", {}).get("part4", {}).get("questions", [])
    p1_count = len(p1_qs)
    p2_count = len(p2_qs)
    p3_count = len(p3_qs)
    p4_count = len(p4_qs)

    p1_per_q = float(body.get("part1_per_question", 0.25))
    p2_per_q = float(body.get("part2_per_question", 1.0))
    p3_per_q = float(body.get("part3_per_question", 0.0))
    p4_per_q = float(body.get("part4_per_question", 0.0))

    req_rubric = body.get("part2_rubric")
    if isinstance(req_rubric, dict) and "1_correct" in req_rubric and "4_correct" in req_rubric:
        p2_rubric = {
            "1_correct": round(float(req_rubric.get("1_correct", 0.1)), 3),
            "2_correct": round(float(req_rubric.get("2_correct", 0.25)), 3),
            "3_correct": round(float(req_rubric.get("3_correct", 0.5)), 3),
            "4_correct": round(float(req_rubric.get("4_correct", 1.0)), 3),
        }
        p2_per_q = p2_rubric["4_correct"]
    else:
        p2_rubric = {
            "1_correct": round(p2_per_q * 0.10, 3),
            "2_correct": round(p2_per_q * 0.25, 3),
            "3_correct": round(p2_per_q * 0.50, 3),
            "4_correct": round(p2_per_q * 1.00, 3),
        }

    exam["scoring"] = {
        "part1_total":        round(p1_per_q * p1_count, 2),
        "part1_per_question": round(p1_per_q, 4),
        "part2_total":        round(p2_per_q * p2_count, 2),
        "part2_per_question": round(p2_per_q, 4),
        "part2_rubric":       p2_rubric,
        "part3_total":        round(p3_per_q * p3_count, 2),
        "part3_per_question": round(p3_per_q, 4),
        "part4_total":        round(p4_per_q * p4_count, 2),
        "part4_per_question": round(p4_per_q, 4),
        "custom_scoring":     True,
    }

    save_exam_record(exam)
    invalidate_exam_list_cache()
    s = exam["scoring"]
    total = round(s["part1_total"] + s["part2_total"] + s["part3_total"] + s["part4_total"], 2)
    
    if total > 10.0:
        msg = f"Đã lưu thang điểm thành công cho đề '{exam.get('title','')}'. (Tổng điểm các câu trong kho: {total}đ. Điểm từng câu sẽ áp dụng chính xác khi bốc ngẫu nhiên làm bài)"
    else:
        msg = f"Đã lưu thang điểm thành công cho đề '{exam.get('title','')}'. (Tổng điểm: {total}đ)"

    return {
        "success": True,
        "message": msg,
        "scoring": exam["scoring"],
        "total": total,
    }


# ===================== PARSER NHẬP ĐỀ TỰ ĐỘNG =====================

def _extract_blocks(text_segment: str) -> List[str]:
    """Tách đoạn văn thành từng khối câu hỏi bắt đầu bằng Câu X:, Bài X:, Cau X: hoặc Question X: (chỉ tách ở đầu dòng để tránh tách nhầm dòng hướng dẫn như '(Từ Câu 1 đến Câu 20...)')."""
    # Khớp Câu X:, [Câu X], (Câu X), Bài X:, Question X:... tại đầu dòng
    pattern = r"(?:^|\n)(?=(?:\s|\{\{/?(?:RED|UNDERLINE)\}\})*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)\s*\d+(?:\]|\))?(?:[\.:\-\/\)]|\s+(?!đến\b|tới\b|và\b)))"
    raw_blocks = re.split(pattern, text_segment, flags=re.IGNORECASE)
    blocks = []
    for b in raw_blocks:
        b_clean = b.strip()
        start_probe = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*", "", b_clean)
        if re.match(r"^(?:\[|\()?(?:C[âa]u|B[àa]i|Question)\s*\d+(?:\]|\))?(?:[\.:\-\/\)]|\s+(?!đến\b|tới\b|và\b))", start_probe, re.IGNORECASE):
            blocks.append(b_clean)

    # Dự phòng: Nếu đề không dùng chữ "Câu/Bài", mà chỉ đánh số "1.", "2." ở đầu dòng
    if not blocks:
        num_pattern = r"(?=(?:^|\n)\s*(?:\[|\()?\d+[\.:\-\)\/]\s+)"
        raw_num_blocks = re.split(num_pattern, text_segment)
        for b in raw_num_blocks:
            b_clean = b.strip()
            if re.match(r"^(?:\[|\()?\d+[\.:\-\)\/]\s+", b_clean):
                blocks.append(b_clean)

    return blocks


def _get_protected_spans(text: str) -> List[tuple]:
    """Lấy danh sách khoảng vị trí của công thức LaTeX ($...$, $$...$$, \\(...\\), \\[...\\]) và thẻ HTML <...>."""
    spans = []
    for m in re.finditer(r"\$\$[\s\S]*?\$\$|\$[^\$]+?\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\)|<[^>]+>", text):
        spans.append((m.start(), m.end()))
    return spans


def _is_in_spans(pos: int, spans: List[tuple]) -> bool:
    for s, e in spans:
        if s <= pos < e:
            return True
    return False


def _is_at_line_start(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    prefix = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}|\s+", "", text[line_start:pos])
    return len(prefix) == 0


def _has_unclosed_paren_on_line(text: str, pos: int) -> bool:
    """Kiểm tra trước vị trí pos trên cùng dòng có dấu '(' chưa đóng hay không (tránh cắt nhầm B) trong '(A + B)')."""
    line_start = text.rfind("\n", 0, pos) + 1
    seg = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", text[line_start:pos])
    depth = 0
    for ch in seg:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
    return depth > 0


def _find_ordered_option_matches(clean_block: str, regex_pattern: str, ordered_keys: tuple, lowercase: bool = False):
    """
    Tìm và chọn chuỗi nhãn phương án hợp lệ theo đúng thứ tự A->B->C->D (hoặc a->b->c->d).
    Tránh cắt nhầm:
    - Chữ B) bên trong hằng đẳng thức '(A + B)', '(A - B)'
    - Chữ D. cuối câu hình học 'cắt BC tại D.' trước A. B. C. D.
    - Tên tệp Tin học 12 như 'A.html', 'B.txt' hoặc thuộc tính bên trong thẻ HTML '<a href=...>'
    - Ký hiệu nằm trong công thức LaTeX '$...$'
    """
    # Không quét phương án bên trong dòng Đáp án / Lời giải ở cuối câu
    search_limit = len(clean_block)
    trail_ans = re.search(r"\n\s*(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:Đáp\s*án|Lời\s*giải|Hướng\s*dẫn(?:\s*giải)?|HD|Đ/A)\s*[:\s]", clean_block, re.IGNORECASE)
    if trail_ans:
        search_limit = trail_ans.start()

    search_text = clean_block[:search_limit]
    spans = _get_protected_spans(search_text)

    candidates = []
    for m in re.finditer(regex_pattern, search_text):
        key_raw = m.group("key_b") or m.group("key_plain")
        key = key_raw.lower() if lowercase else key_raw.upper()
        key_pos = m.start("key_b") if m.group("key_b") else m.start("key_plain")

        # Bỏ qua nếu nằm trong công thức $...$ hoặc thẻ HTML <...>
        if _is_in_spans(key_pos, spans):
            continue

        # Với nhãn không có ngoặc bao (ví dụ A. B) C: D-)
        if not m.group("bracket"):
            sep = m.group("sep")
            sep_pos = m.start("sep")
            after_sep = search_text[sep_pos + 1:]

            # Tránh cắt nhầm A-B, A/B, A:B
            if sep in (":", "/", "-"):
                if after_sep and not re.match(r"^(?:\s|\{\{)", after_sep):
                    continue

            # Tránh cắt nhầm B) trong '(A + B)', '(A - B)', 'f(B)'
            if sep == ")":
                if _has_unclosed_paren_on_line(search_text, key_pos):
                    continue
                if after_sep and re.match(r"^[\^\(]", after_sep):
                    continue

            # Tránh cắt nhầm phần mở rộng file Tin học như 'A.html', 'B.txt', 'C.css'
            if sep == ".":
                if re.match(r"^(?:html?|txt|docx?|pdf|css|js|py|png|jpe?g|gif|webp)\b", after_sep, re.IGNORECASE):
                    continue

        candidates.append((key, m))

    if len(candidates) < 2:
        return [m for _, m in candidates], search_limit

    order_map = {k: i for i, k in enumerate(ordered_keys)}

    # Sinh tất cả chuỗi con tăng dần chặt theo thứ tự A < B < C < D (số lượng candidate mỗi câu nhỏ nên rất nhanh)
    best_chains = []

    def _dfs(start_idx: int, last_rank: int, path: list):
        if len(path) >= 2:
            best_chains.append(list(path))
        for idx in range(start_idx, len(candidates)):
            k, m = candidates[idx]
            rk = order_map.get(k, -1)
            if rk > last_rank:
                path.append((rk, m))
                _dfs(idx + 1, rk, path)
                path.pop()

    # Giới hạn bảo vệ nếu có câu cực dài bất thường
    if len(candidates) <= 24:
        _dfs(0, -1, [])
    else:
        # Tham lam tìm chuỗi tốt nhất bắt đầu từ từng nhãn đầu (A)
        for i, (k, m) in enumerate(candidates):
            if order_map.get(k) == 0:
                path = [(0, m)]
                cur_rank = 0
                for j in range(i + 1, len(candidates)):
                    kj, mj = candidates[j]
                    rkj = order_map.get(kj, -1)
                    if rkj > cur_rank:
                        path.append((rkj, mj))
                        cur_rank = rkj
                if len(path) >= 2:
                    best_chains.append(path)

    if not best_chains:
        return [], search_limit

    def _chain_score(chain):
        starts_at_first = 1 if chain[0][0] == 0 else 0
        length = len(chain)
        line_starts = sum(1 for _, m in chain if _is_at_line_start(search_text, m.start()))
        first_pos = chain[0][1].start()
        return (starts_at_first, length, line_starts, first_pos)

    chosen = max(best_chains, key=_chain_score)
    return [m for _, m in chosen], search_limit


def _parse_part1_block(q_block: str, allow_lowercase: bool = False, create_empty_if_missing: bool = False) -> Optional[dict]:
    """Phân tích một khối câu hỏi thành câu trắc nghiệm 4 lựa chọn (Phần I)."""
    clean_block = q_block

    # Ưu tiên số 1: Luôn tìm các phương án IN HOA A, B, C, D theo đúng thứ tự
    upper_opt_regex = r'(?:^|(?<=[\s\n>])|(?<=\}\}))(?P<prefix>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?:(?P<bracket>[\(\[])(?P<key_b>[A-D])[\)\]]|(?P<key_plain>[A-D])(?P<sep>[\.\)\:\/\-]))\s*(?P<mid>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?P<post>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)'
    matches, search_limit = _find_ordered_option_matches(clean_block, upper_opt_regex, ("A", "B", "C", "D"), lowercase=False)

    # Nếu không tìm thấy đủ ít nhất 2 phương án viết hoa A-D VÀ allow_lowercase=True, mới thử tìm chữ thường a-d
    if len(matches) < 2 and allow_lowercase:
        lower_opt_regex = r'(?:^|(?<=[\s\n>])|(?<=\}\}))(?P<prefix>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?:(?P<bracket>[\(\[])(?P<key_b>[a-d])[\)\]]|(?P<key_plain>[a-d])(?P<sep>[\.\)\:\/\-]))\s*(?P<mid>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?P<post>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)'
        matches, search_limit = _find_ordered_option_matches(clean_block, lower_opt_regex, ("a", "b", "c", "d"), lowercase=True)

    # Nếu không tìm thấy ít nhất 2 phương án
    if len(matches) < 2:
        if create_empty_if_missing:
            # Vẫn giữ câu hỏi, tạo 4 lựa chọn trống để giáo viên bổ sung thay vì làm mất câu
            raw_q_text = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", clean_block, flags=re.IGNORECASE)
            q_text = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_q_text).strip()
            return {
                "text": q_text,
                "options": {"A": "", "B": "", "C": "", "D": ""},
                "answer": "A",
                "explanation": ""
            }
        return None

    # Trích xuất ảnh nếu có
    image_url = ""
    img_match = re.search(r"\[IMAGE:\s*([^\]]+)\]", clean_block)
    if img_match:
        image_url = img_match.group(1).strip()
    else:
        md_img = re.search(r"!\[[^\]]*\]\(([^)]+)\)", clean_block)
        if md_img:
            image_url = md_img.group(1).strip()

    first_opt_start = matches[0].start()
    raw_q_text = clean_block[:first_opt_start].strip()
    raw_q_text = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", raw_q_text, flags=re.IGNORECASE)
    raw_q_text = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_q_text)
    raw_q_text = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", raw_q_text)
    raw_q_text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", raw_q_text)
    raw_q_text = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", raw_q_text, flags=re.IGNORECASE|re.MULTILINE)
    raw_q_text = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", raw_q_text, flags=re.IGNORECASE)
    q_text = raw_q_text.strip()

    options = {"A": "", "B": "", "C": "", "D": ""}
    detected_answer = ""

    for idx, m in enumerate(matches):
        key = (m.group("key_b") or m.group("key_plain")).upper()
        content_start = m.end()
        content_end = matches[idx + 1].start() if idx + 1 < len(matches) else search_limit
        raw_val = clean_block[content_start:content_end].strip()
        full_opt_str = clean_block[m.start():content_end]

        is_marked = False
        if "{{RED}}" in full_opt_str or "{{UNDERLINE}}" in full_opt_str:
            is_marked = True
        elif re.search(r"(\*\s*$|^\s*\*|\[[xX]\]|\(đúng\)|\(Đúng\))", raw_val):
            is_marked = True

        val = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_val)
        val = re.sub(r"(\*\s*$|^\s*\*|\[[xX]\]|\(đúng\)|\(Đúng\))", "", val)
        val = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", val)
        val = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", val, flags=re.IGNORECASE|re.MULTILINE)
        val = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", val, flags=re.IGNORECASE).strip()

        options[key] = val
        if is_marked and not detected_answer:
            detected_answer = key

    if not detected_answer:
        ans_match = re.search(r"(?:Đáp án|Đ/A|KQ)[:\s]+([A-D])\b", q_block, re.IGNORECASE)
        if ans_match:
            detected_answer = ans_match.group(1).upper()

    res_part1 = {
        "text": _sanitize_math_symbols(q_text),
        "options": {k: _sanitize_math_symbols(v) for k, v in options.items()},
        "answer": detected_answer or "A",
        "explanation": ""
    }
    if image_url:
        res_part1["image"] = image_url
    return res_part1


def _parse_part2_block(q_block: str, doc_has_red: bool = False, create_empty_if_missing: bool = False) -> Optional[dict]:
    """Phân tích một khối câu hỏi thành câu trắc nghiệm Đúng/Sai (Phần II)."""
    clean_block = q_block

    item_regex = r'(?:^|(?<=[\s\n>])|(?<=\}\}))(?P<prefix>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?:(?P<bracket>[\(\[])(?P<key_b>[a-d])[\)\]]|(?P<key_plain>[a-d])(?P<sep>[\.\)\:\/\-]))\s*(?P<mid>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)(?P<post>(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*)'
    matches, search_limit_p2 = _find_ordered_option_matches(clean_block, item_regex, ("a", "b", "c", "d"), lowercase=True)

    # Trích xuất ảnh nếu có
    image_url = ""
    img_match = re.search(r"\[IMAGE:\s*([^\]]+)\]", clean_block)
    if img_match:
        image_url = img_match.group(1).strip()
    else:
        md_img = re.search(r"!\[[^\]]*\]\(([^)]+)\)", clean_block)
        if md_img:
            image_url = md_img.group(1).strip()

    if len(matches) < 2:
        if create_empty_if_missing:
            raw_desc = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", clean_block, flags=re.IGNORECASE)
            raw_desc = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_desc)
            raw_desc = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", raw_desc)
            raw_desc = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", raw_desc)
            raw_desc = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", raw_desc, flags=re.IGNORECASE|re.MULTILINE)
            raw_desc = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", raw_desc, flags=re.IGNORECASE).strip()
            res_p2_empty = {
                "text": _sanitize_math_symbols(raw_desc),
                "items": {
                    "a": {"text": "", "answer": True},
                    "b": {"text": "", "answer": False},
                    "c": {"text": "", "answer": True},
                    "d": {"text": "", "answer": False}
                }
            }
            if image_url:
                res_p2_empty["image"] = image_url
            return res_p2_empty
        return None

    first_item_start = matches[0].start()
    raw_desc = clean_block[:first_item_start].strip()
    raw_desc = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", raw_desc, flags=re.IGNORECASE)
    raw_desc = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_desc)
    raw_desc = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", raw_desc)
    raw_desc = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", raw_desc)
    raw_desc = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", raw_desc, flags=re.IGNORECASE|re.MULTILINE)
    raw_desc = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", raw_desc, flags=re.IGNORECASE).strip()
    q_desc = raw_desc

    q_has_red = "{{RED}}" in clean_block or "{{UNDERLINE}}" in clean_block
    items = {}

    for idx, m in enumerate(matches):
        key = (m.group("key_b") or m.group("key_plain")).lower()
        content_start = m.end()
        content_end = matches[idx + 1].start() if idx + 1 < len(matches) else search_limit_p2
        raw_val = clean_block[content_start:content_end].strip()
        full_item_str = clean_block[m.start():content_end]

        ans = True
        if "{{RED}}" in full_item_str or "{{UNDERLINE}}" in full_item_str:
            ans = True
        elif q_has_red or doc_has_red:
            ans = False
        elif re.search(r"[\(\[\{]?(?:Sai|S)[\)\]\}]?\s*$", raw_val, re.IGNORECASE):
            ans = False
        elif re.search(r"[\(\[\{]?(?:Đúng|Đ|D)[\)\]\}]?\s*$", raw_val, re.IGNORECASE):
            ans = True

        val = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", raw_val)
        val = re.sub(r"[\(\[\{]?(?:Sai|S|Đúng|Đ|D)[\)\]\}]?\s*$", "", val, flags=re.IGNORECASE)
        val = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", val)
        val = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", val, flags=re.IGNORECASE|re.MULTILINE)
        val = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", val, flags=re.IGNORECASE).strip()
        items[key] = {"text": _sanitize_math_symbols(val), "answer": ans}

    res_p2 = {
        "text": _sanitize_math_symbols(q_desc),
        "items": items
    }
    if image_url:
        res_p2["image"] = image_url
    return res_p2


def _parse_part3_block(q_block: str) -> dict:
    """Phân tích câu trả lời ngắn (Phần III)."""
    # Trích xuất ảnh nếu có
    image_url = ""
    img_match = re.search(r"\[IMAGE:\s*([^\]]+)\]", q_block)
    if img_match:
        image_url = img_match.group(1).strip()
    else:
        md_img = re.search(r"!\[[^\]]*\]\(([^)]+)\)", q_block)
        if md_img:
            image_url = md_img.group(1).strip()

    clean_q = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", q_block, flags=re.IGNORECASE)
    clean_q = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", clean_q)
    clean_q = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", clean_q)
    clean_q = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", clean_q)
    clean_q = re.sub(r"(?:^|\n)\s*Hình(?:\s*minh\s*họa|\s*vẽ)?(?:\s*bên)?[:\s\.]*$", "", clean_q, flags=re.IGNORECASE|re.MULTILINE)
    clean_q = re.sub(r"(?:^|\n)\s*Hình\s*:\s*[^\n]+", "", clean_q, flags=re.IGNORECASE).strip()

    ans_match = re.search(r"(?:^|\n)\s*(?:Đáp án|KQ|Kết quả|Đ/A)[:\s]+([^\n]+)", clean_q, re.IGNORECASE)
    if not ans_match:
        ans_match = re.search(r"(?:Đáp án|KQ|Đ/A)[:\s]+([^\n]+)", clean_q, re.IGNORECASE)
    answer = ""
    if ans_match:
        answer = ans_match.group(1).strip()
        clean_q = clean_q[:ans_match.start()].strip()

    clean_ans = _sanitize_math_symbols(answer)
    res_p3 = {
        "text": _sanitize_math_symbols(clean_q),
        "answer": clean_ans,
        "accepted_answers": [clean_ans] if clean_ans else [],
        "tolerance": 0.01,
        "explanation": ""
    }
    if image_url:
        res_p3["image"] = image_url
    return res_p3


_PART4_ANSWER_MARKER_RE = re.compile(
    r"(?:^|\n)\s*(?:[\•\-\*\+]\s*)?(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*"
    r"(?:"
    r"H[ƯU][ỚO]NG\s*D[ẪA]N\s*CH[ẤA]M(?:\s*(?:&|V[ÀA])\s*THANG\s*ĐI[ỂE]M)?(?:\s*THAM\s*KH[ẢA]O)?|"
    r"THANG\s*ĐI[ỂE]M(?:\s*(?:&|V[ÀA])\s*H[ƯU][ỚO]NG\s*D[ẪA]N\s*CH[ẤA]M)?(?:\s*THAM\s*KH[ẢA]O)?|"
    r"H[ƯU][ỚO]NG\s*D[ẪA]N\s*GI[ẢA]I(?:\s*THAM\s*KH[ẢA]O)?|"
    r"Đ[ÁA]P\s*[ÁA]N(?:\s*(?:&|V[ÀA])\s*(?:THANG\s*ĐI[ỂE]M|H[ƯU][ỚO]NG\s*D[ẪA]N(?:\s*CH[ẤA]M)?))?(?:\s*THAM\s*KH[ẢA]O)?|"
    r"L[ỜO]I\s*GI[ẢA]I(?:\s*THAM\s*KH[ẢA]O)?|"
    r"B[ÀA]I\s*GI[ẢA]I(?:\s*THAM\s*KH[ẢA]O)?|"
    r"G[ỢO]I\s*[ÝY](?:\s*GI[ẢA]I|\s*TR[ẢA]\s*L[ỜO]I|\s*CH[ẤA]M)?|"
    r"HD\s*CH[ẤA]M|"
    r"H[ƯU][ỚO]NG\s*D[ẪA]N(?=\s*:)"
    r")\s*(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*[:\-–]?",
    re.IGNORECASE,
)


def split_part4_question_and_answer(clean_q: str) -> tuple:
    """Tách nội dung đề bài Tự luận (hiển thị cho học sinh) và Hướng dẫn chấm / Đáp án mẫu (ẩn với học sinh, dùng cho GV & AI)."""
    if not clean_q:
        return "", "", 1.0, []

    m = _PART4_ANSWER_MARKER_RE.search(clean_q)
    if m:
        q_stem = clean_q[:m.start()].strip()
        sample_answer = clean_q[m.end():].strip()
    else:
        q_stem = clean_q.strip()
        sample_answer = ""

    # Trích xuất điểm tối đa nếu đầu câu có dạng "(1,0 điểm):" hoặc "(2.5 điểm):"
    max_score = 1.0
    score_m = re.match(r"^\(\s*(\d+(?:[.,]\d+)?)\s*(?:điểm|đ|point|pts)\s*\)\s*[:.\-–]?\s*", q_stem, re.IGNORECASE)
    if score_m:
        try:
            max_score = float(score_m.group(1).replace(",", "."))
        except ValueError:
            max_score = 1.0

    # Tự động trích xuất các ý chấm điểm nếu có dạng "• ... (0,25 điểm)"
    parsed_criteria = []
    if sample_answer:
        for line in sample_answer.splitlines():
            cm = re.search(r"\(\s*(\d+(?:[.,]\d+)?)\s*(?:điểm|đ)\s*\)", line, re.IGNORECASE)
            if cm:
                try:
                    pts = float(cm.group(1).replace(",", "."))
                except ValueError:
                    continue
                cname = re.sub(r"^[\•\-\*\+\s]+", "", line[:cm.start()]).strip().rstrip(".:-– ")
                if not cname:
                    cname = re.sub(r"^[\•\-\*\+\s]+", "", line).strip()
                if cname and pts > 0:
                    parsed_criteria.append({"name": cname[:140], "points": pts})

    if parsed_criteria and abs(sum(c["points"] for c in parsed_criteria) - max_score) <= 0.15:
        criteria = parsed_criteria
    else:
        half = round(max_score * 0.5, 2)
        criteria = [
            {"name": "Phương pháp và lập luận", "points": half},
            {"name": "Kết quả chính xác", "points": round(max_score - half, 2)}
        ]

    return q_stem, sample_answer, max_score, criteria


def _parse_part4_block(q_block: str) -> dict:
    """Phân tích câu hỏi Tự luận (Phần IV), tách riêng Đề bài và Đáp án / Hướng dẫn chấm."""
    img_m = re.search(r"\[IMAGE:\s*([^\]]+)\]", q_block)
    image_url = img_m.group(1).strip() if img_m else ""
    if not image_url:
        md_img = re.search(r"!\[[^\]]*\]\(([^)]+)\)", q_block)
        if md_img:
            image_url = md_img.group(1).strip()

    clean_q = re.sub(r"\[IMAGE:\s*[^\]]+\]", "", q_block)
    clean_q = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", clean_q).strip()
    clean_q = re.sub(r"^(?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:\[|\()?(?:C[âa]u|B[àa]i|Question)?\s*\d+(?:\]|\))?[\.:\-\/\s]*", "", clean_q, flags=re.IGNORECASE)
    clean_q = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", clean_q).strip()

    q_stem, sample_answer, max_score, criteria = split_part4_question_and_answer(clean_q)

    # Tạo tiêu đề ngắn gọn (bỏ tiền tố "(1,0 điểm):" khi tạo tiêu đề)
    title_base = re.sub(r"^\(\s*\d+(?:[.,]\d+)?\s*(?:điểm|đ|point|pts)\s*\)\s*[:.\-–]?\s*", "", q_stem, flags=re.IGNORECASE).strip()
    first_sentence = title_base.split("\n")[0].split(".")[0][:60].strip()

    q_p4_item = {
        "text": _sanitize_math_symbols(q_stem),
        "title": first_sentence or "Câu tự luận",
        "rubric": {
            "max_score": max_score,
            "criteria": criteria,
            "sample_answer": _sanitize_math_symbols(sample_answer) if sample_answer else ""
        }
    }
    if image_url:
        q_p4_item["image"] = image_url
    return q_p4_item



@router.post("/parse-text")
async def parse_exam_text(payload: dict):
    """
    Phân tích văn bản đề thi thô thành cấu trúc các phần thi chuẩn.
    Hỗ trợ nhận diện các định dạng: Câu 1, A., B., C., D., a), b), c), d), Đáp án:...
    Bảo toàn 100% số lượng câu hỏi trong tài liệu, không làm mất bất kỳ câu hỏi nào.
    """
    text = payload.get("text", "").strip()
    if not text:
        raise HTTPException(400, "Văn bản đề thi không được để trống!")

    # Chuẩn hóa ngắt dòng và khoảng trắng không ngắt
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")

    parsed = {
        "title": "",
        "subject": "",
        "grade": "12",
        "duration_minutes": 50,
        "department_name": "Sở GD&ĐT Tây Ninh",
        "school_name": "Trường THPT Long Cang",
        "parts": {
            "part1": {"name": "Phần I. Trắc nghiệm nhiều lựa chọn", "instruction": "", "questions": []},
            "part2": {"name": "Phần II. Trắc nghiệm Đúng / Sai", "instruction": "", "questions": []},
            "part3": {"name": "Phần III. Trả lời ngắn", "instruction": "", "questions": []},
            "part4": {"name": "Phần IV. Tự luận", "instruction": "", "questions": []}
        }
    }

    # 0. Tự động nhận diện Tên Sở GD&ĐT và Tên Trường từ phần đầu tài liệu (header)
    head_text = text[:1500]
    dept_match = re.search(
        r"(S[ỞO]\s*(?:GI[ÁA]O\s*D[ỤU]C\s*(?:V[ÀA]|&)\s*Đ[ÀA]O\s*T[ẠA]O|GD\s*[\&và+-]\s*ĐT|GD-ĐT|GDĐT)[^\n\r,•|─\-_]+)",
        head_text,
        re.IGNORECASE
    )
    if dept_match:
        cand_dept = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", dept_match.group(1)).strip()
        cand_dept = re.sub(r"[\.]{2,}|[─\-_]+", "", cand_dept).strip()
        if len(cand_dept) >= 6 and not cand_dept.endswith("..."):
            parsed["department_name"] = cand_dept

    school_match = re.search(
        r"((?:TR[ƯU][ỜO]NG\s+)?(?:THPT|THCS|TI[ỂE]U\s*H[ỌO]C|PTDTNT|TRUNG\s*H[ỌO]C\s*(?:PH[ỔO]\s*TH[ÔO]NG|C[ƠO]\s*S[ỞO]))\s+[^\n\r,•|─\-_]+)",
        head_text,
        re.IGNORECASE
    )
    if school_match:
        cand_school = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", school_match.group(1)).strip()
        cand_school = re.sub(r"[\.]{2,}|[─\-_]+", "", cand_school).strip()
        if len(cand_school) >= 6 and not cand_school.endswith("..."):
            parsed["school_name"] = cand_school

    # 1. Trích xuất tiêu đề nếu có
    title_match = re.search(r"(?:ĐỀ KIỂM TRA|BÀI KIỂM TRA|ĐỀ THI)[^\n]+", text, re.IGNORECASE)
    if title_match:
        parsed["title"] = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", title_match.group(0)).strip()
    else:
        first_line = text.split("\n")[0].strip()
        if len(first_line) > 5 and not first_line.lower().startswith("câu"):
            parsed["title"] = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", first_line).strip()

    # Tự động nhận diện môn học từ tiêu đề hoặc nội dung (Ưu tiên môn ghép dài trước, tránh nhận diện nhầm)
    search_haystack = ((parsed["title"] or "") + " " + text[:1500]).lower()
    subj_checks = [
        # 1. Các môn ghép hoặc có thể gây nhầm lẫn nếu xét sau
        ("Lịch sử và Địa lí", r"(?:lịch\s*sử\s*và\s*địa\s*l[íyý])"),
        ("Khoa học tự nhiên", r"(?:khoa\s*học\s*tự\s*nhiên|khtn)"),
        ("Giáo dục kinh tế và pháp luật", r"(?:gdkt|kinh\s*tế\s*và\s*pháp\s*luật)"),
        ("Tự nhiên và Xã hội", r"(?:tự\s*nhiên\s*và\s*xã\s*hội|tnxh)"),
        ("Giáo dục quốc phòng", r"(?:giáo\s*dục\s*quốc\s*phòng|quốc\s*phòng|gdqp|qpan)"),
        ("Giáo dục thể chất", r"(?:giáo\s*dục\s*thể\s*chất|thể\s*dục|gdtc)"),
        ("Giáo dục công dân", r"(?:gdcd|giáo\s*dục\s*công\s*dân)"),
        ("Hoạt động trải nghiệm", r"(?:hoạt\s*động\s*trải\s*nghiệm|hđtn)"),
        # 2. Các môn học đơn (Lưu ý: Vật lí tránh nhầm với Địa lí bằng negative lookbehind)
        ("Vật lí", r"(?:vật\s*l[íyý]|môn\s*l[íyý]\b|(?<!địa\s)(?<!địa\s\s)\bl[íyý]\s*1[0-2]\b)"),
        ("Địa lí", r"(?:địa\s*l[íyý]|môn\s*địa\b|\bđịa\s*1[0-2]\b)"),
        ("Sinh học", r"(?:sinh\s*học|môn\s*sinh\b|\bsinh\s*1[0-2]\b)"),
        ("Toán học", r"(?:toán\s*học|môn\s*toán\b|\btoán\s*1[0-2]\b)"),
        ("Hóa học", r"(?:hóa\s*học|môn\s*hóa\b|\bhóa\s*1[0-2]\b)"),
        ("Lịch sử", r"(?:lịch\s*sử|môn\s*sử\b|\bsử\s*1[0-2]\b)"),
        ("Tiếng Anh", r"(?:tiếng\s*anh|english|\banh\s*1[0-2]\b)"),
        ("Ngữ văn", r"(?:ngữ\s*văn|văn\s*học|\bvăn\s*1[0-2]\b)"),
        ("Tiếng Việt", r"(?:tiếng\s*việt\b)"),
        ("Tin học", r"(?:tin\s*học|\btin\s*1[0-2]\b)"),
        ("Mỹ thuật", r"(?:m[ỹĩ]\s*thu[ậa]t|\bmt\s*1[0-2]\b)"),
        ("Âm nhạc", r"(?:âm\s*nhạc|\ban\s*1[0-2]\b)"),
        ("Công nghệ", r"(?:công\s*nghệ|\bcn\s*1[0-2]\b)"),
        ("Đạo đức", r"(?:đạo\s*đức\b)"),
    ]
    for subj_name, pattern in subj_checks:
        if re.search(pattern, search_haystack):
            parsed["subject"] = subj_name
            break

    # Nhận diện khối lớp
    grade_match = re.search(r"\b(?:Lớp|Khối)\s*(1[0-2]|[6-9])\b|\b(1[0-2]|[6-9])\b", (parsed["title"] or "") + " " + text[:400], re.IGNORECASE)
    if grade_match:
        parsed["grade"] = grade_match.group(1) or grade_match.group(2)

    has_red_keys = "{{RED}}" in text

    # 2. Phân chia các phần (PHẦN I, PHẦN II, PHẦN III, PHẦN IV)
    # Regex an toàn: CHỈ khớp các tiêu đề phân mục đề thi thực sự ở đầu dòng
    # Tuyệt đối KHÔNG khớp các cụm từ nội dung câu hỏi như 'phần cứng', 'phần mềm', 'phần trăm', 'phần tử'...
    part_header_pattern = re.compile(
        r"(?:^|\n)\s*((?:\{\{/?(?:RED|UNDERLINE)\}\}\s*)*(?:PHẦN|Phần|PART|Part)\s+"
        r"(?:I{1,3}|IV|[1-4]|thứ\s*(?:nhất|một|hai|ba|bốn|tư)|[ABCD](?=[.:\-\s\(\)]))"
        r"(?![a-zA-Z\u00C0-\u1EF9])"
        r"[^\n]*)",
        re.IGNORECASE
    )

    EXCLUDE_KEYWORDS = ["phần cứng", "phần mềm", "phần trăm", "phần tử", "phần lớn", "phần nhỏ", "phần nào", "phần này", "phần kia"]

    raw_matches = list(part_header_pattern.finditer(text))
    valid_matches = []
    for m in raw_matches:
        h_text = m.group(1).strip()
        h_lower = h_text.lower()
        if any(kw in h_lower for kw in EXCLUDE_KEYWORDS):
            continue
        valid_matches.append((m.start(1), m.end(1), h_text))

    sections = {"part1": "", "part2": "", "part3": "", "part4": ""}

    if valid_matches:
        for idx, (m_start, m_end, header) in enumerate(valid_matches):
            next_start = valid_matches[idx + 1][0] if idx + 1 < len(valid_matches) else len(text)
            content = text[m_end:next_start]

            h_clean = re.sub(r"\{\{/?(?:RED|UNDERLINE)\}\}", "", header).strip()
            target_part = None
            if re.search(r"(?:PHẦN|Phần)\s*(?:I\b|1\b|A\b|thứ\s*nhất|thứ\s*một)", h_clean, re.IGNORECASE):
                target_part = "part1"
            elif re.search(r"(?:PHẦN|Phần)\s*(?:II\b|2\b|B\b|thứ\s*hai)", h_clean, re.IGNORECASE):
                target_part = "part2"
            elif re.search(r"(?:PHẦN|Phần)\s*(?:III\b|3\b|C\b|thứ\s*ba)", h_clean, re.IGNORECASE):
                target_part = "part3"
            elif re.search(r"(?:PHẦN|Phần)\s*(?:IV\b|4\b|D\b|thứ\s*bốn|thứ\s*tư)", h_clean, re.IGNORECASE):
                target_part = "part4"

            if target_part:
                sections[target_part] += "\n" + content

        # Xử lý từng phần khi có phân mục rõ ràng
        # Phần I: Luôn giữ toàn bộ các câu trong Phần I
        p1_blocks = _extract_blocks(sections["part1"])
        for q_block in p1_blocks:
            # Thử phân tích dạng trắc nghiệm (hỗ trợ cả A-D lẫn a-d)
            p1_res = _parse_part1_block(q_block, allow_lowercase=True, create_empty_if_missing=True)
            if p1_res:
                p1_res["id"] = f"p1_q{len(parsed['parts']['part1']['questions']) + 1}"
                parsed["parts"]["part1"]["questions"].append(p1_res)

        # Phần II: Trắc nghiệm Đúng/Sai
        p2_blocks = _extract_blocks(sections["part2"])
        for q_block in p2_blocks:
            p2_res = _parse_part2_block(q_block, doc_has_red=has_red_keys, create_empty_if_missing=True)
            if p2_res:
                p2_res["id"] = f"p2_q{len(parsed['parts']['part2']['questions']) + 1}"
                parsed["parts"]["part2"]["questions"].append(p2_res)

        # Phần III: Trả lời ngắn
        p3_blocks = _extract_blocks(sections["part3"])
        for q_block in p3_blocks:
            p3_res = _parse_part3_block(q_block)
            p3_res["id"] = f"p3_q{len(parsed['parts']['part3']['questions']) + 1}"
            parsed["parts"]["part3"]["questions"].append(p3_res)

        # Phần IV: Tự luận
        p4_blocks = _extract_blocks(sections["part4"])
        for q_block in p4_blocks:
            q_p4_item = _parse_part4_block(q_block)
            q_p4_item["id"] = f"p4_q{len(parsed['parts']['part4']['questions']) + 1}"
            parsed["parts"]["part4"]["questions"].append(q_p4_item)

    else:
        # TRƯỜNG HỢP ĐỀ KHÔNG CÓ TIÊU ĐỀ PHẦN I, PHẦN II (ví dụ đề 20 câu trắc nghiệm thuần túy):
        # Trích xuất toàn bộ các câu hỏi trong tài liệu
        all_blocks = _extract_blocks(text)
        for b in all_blocks:
            # 1. Kiểm tra xem có phải câu hỏi Đúng/Sai (Phần II) hay không (phải có từ khóa khẳng định hoặc đúng sai)
            is_explicit_tf = bool(re.search(r"(?:khẳng định sau đúng hay sai|xét tính đúng sai|xét các mệnh đề|xét các khẳng định)", b, re.IGNORECASE))
            if is_explicit_tf:
                p2_res = _parse_part2_block(b, doc_has_red=has_red_keys)
                if p2_res:
                    p2_res["id"] = f"p2_q{len(parsed['parts']['part2']['questions']) + 1}"
                    parsed["parts"]["part2"]["questions"].append(p2_res)
                    continue

            # 2. Thử dạng Trắc nghiệm 4 lựa chọn (Phần I - A, B, C, D)
            p1_res = _parse_part1_block(b, allow_lowercase=False)
            if p1_res:
                p1_res["id"] = f"p1_q{len(parsed['parts']['part1']['questions']) + 1}"
                parsed["parts"]["part1"]["questions"].append(p1_res)
                continue

            # 3. Thử dạng Trắc nghiệm với nhãn a), b), c), d)
            p1_lower = _parse_part1_block(b, allow_lowercase=True)
            if p1_lower:
                p1_lower["id"] = f"p1_q{len(parsed['parts']['part1']['questions']) + 1}"
                parsed["parts"]["part1"]["questions"].append(p1_lower)
                continue

            # 4. Kiểm tra xem có phải Tự luận kèm Hướng dẫn chấm / Lời giải (Phần IV) hoặc Trả lời ngắn (Phần III)
            if _PART4_ANSWER_MARKER_RE.search(b):
                p4_res = _parse_part4_block(b)
                p4_res["id"] = f"p4_q{len(parsed['parts']['part4']['questions']) + 1}"
                parsed["parts"]["part4"]["questions"].append(p4_res)
                continue

            has_ans_line = bool(re.search(r"(?:Đáp án|KQ|Kết quả|Đ/A)[:\s]+[^\n]+", b, re.IGNORECASE))
            if has_ans_line:
                p3_res = _parse_part3_block(b)
                p3_res["id"] = f"p3_q{len(parsed['parts']['part3']['questions']) + 1}"
                parsed["parts"]["part3"]["questions"].append(p3_res)
                continue

            # 5. Mặc định đưa vào Phần I để giáo viên chỉnh sửa, TUYỆT ĐỐI KHÔNG LÀM MẤT CÂU
            p1_fallback = _parse_part1_block(b, allow_lowercase=True, create_empty_if_missing=True)
            if p1_fallback:
                p1_fallback["id"] = f"p1_q{len(parsed['parts']['part1']['questions']) + 1}"
                parsed["parts"]["part1"]["questions"].append(p1_fallback)

    # Đảm bảo tổng số câu tìm được: nếu sau các bước mà vẫn rỗng, quét toàn bộ dòng
    total_found = (
        len(parsed["parts"]["part1"]["questions"])
        + len(parsed["parts"]["part2"]["questions"])
        + len(parsed["parts"]["part3"]["questions"])
        + len(parsed["parts"]["part4"]["questions"])
    )
    if total_found == 0:
        all_blocks = _extract_blocks(text)
        for b in all_blocks:
            p1_c = _parse_part1_block(b, allow_lowercase=True, create_empty_if_missing=True)
            if p1_c:
                p1_c["id"] = f"p1_q{len(parsed['parts']['part1']['questions']) + 1}"
                parsed["parts"]["part1"]["questions"].append(p1_c)

    return {
        "success": True,
        "parsed": parsed,
        "summary": {
            "part1_count": len(parsed["parts"]["part1"]["questions"]),
            "part2_count": len(parsed["parts"]["part2"]["questions"]),
            "part3_count": len(parsed["parts"]["part3"]["questions"]),
            "part4_count": len(parsed["parts"]["part4"]["questions"]),
            "total_count": (
                len(parsed["parts"]["part1"]["questions"])
                + len(parsed["parts"]["part2"]["questions"])
                + len(parsed["parts"]["part3"]["questions"])
                + len(parsed["parts"]["part4"]["questions"])
            )
        }
    }


# ===================== TẢI MẪU SOẠN ĐỀ THI =====================

@router.get("/template/download")
async def download_exam_template(format: str = Query("txt", pattern="^(txt|json|docx)$")):
    """Tải file mẫu soạn đề thi (.txt, .json hoặc .docx) để giáo viên nhập nội dung."""
    
    STANDARD_PART1 = [
        {
            "q": "Câu 1: Cho hàm số $y = f(x)$ có đạo hàm $f'(x) = x(x - 1)^2(x + 2)$. Số điểm cực trị của hàm số đã cho là:",
            "options": [("A", "1"), ("B", "2"), ("C", "3"), ("D", "4")],
            "correct": "B"
        },
        {
            "q": "Câu 2: Tập xác định của hàm số $y = \\log_2(x - 3)$ là:",
            "options": [("A", "$(-\\infty; 3)$"), ("B", "$\\mathbb{R} \\setminus \\{3\\}$"), ("C", "$[3; +\\infty)$"), ("D", "$(3; +\\infty)$")],
            "correct": "D"
        },
        {
            "q": "Câu 3: Tiệm cận đứng của đồ thị hàm số $y = \\frac{2x - 1}{x + 1}$ là đường thẳng có phương trình:",
            "options": [("A", "$x = 2$"), ("B", "$x = \\frac{1}{2}$"), ("C", "$x = -1$"), ("D", "$y = 2$")],
            "correct": "C"
        },
        {
            "q": "Câu 4: Giá trị lớn nhất của hàm số $f(x) = x^3 - 3x + 2$ trên đoạn $[0; 2]$ bằng:",
            "options": [("A", "0"), ("B", "2"), ("C", "4"), ("D", "6")],
            "correct": "C"
        },
        {
            "q": "Câu 5: Họ tất cả các nguyên hàm của hàm số $f(x) = e^{2x} + \\cos x$ là:",
            "options": [
                ("A", "$\\frac{1}{2}e^{2x} + \\sin x + C$"),
                ("B", "$2e^{2x} - \\sin x + C$"),
                ("C", "$\\frac{1}{2}e^{2x} - \\sin x + C$"),
                ("D", "$2e^{2x} + \\sin x + C$")
            ],
            "correct": "A"
        },
        {
            "q": "Câu 6: Trong không gian $Oxyz$, cho mặt phẳng $(P): 2x - 3y + z - 5 = 0$. Một vectơ pháp tuyến của $(P)$ là:",
            "options": [
                ("A", "$\\vec{n} = (2; -3; -5)$"),
                ("B", "$\\vec{n} = (2; 3; 1)$"),
                ("C", "$\\vec{n} = (2; -3; 1)$"),
                ("D", "$\\vec{n} = (-2; 3; 1)$")
            ],
            "correct": "C"
        },
        {
            "q": "Câu 7: Trong không gian $Oxyz$, toạ độ tâm $I$ và bán kính $R$ của mặt cầu $(S): (x - 1)^2 + (y + 2)^2 + (z - 3)^2 = 16$ là:",
            "options": [
                ("A", "$I(1; -2; 3), R = 4$"),
                ("B", "$I(-1; 2; -3), R = 4$"),
                ("C", "$I(1; -2; 3), R = 16$"),
                ("D", "$I(-1; 2; -3), R = 16$")
            ],
            "correct": "A"
        },
        {
            "q": "Câu 8: Cho khối chóp $S.ABC$ có đáy $ABC$ là tam giác vuông tại $B$, $AB = a$, $BC = a\\sqrt{3}$, $SA$ vuông góc với mặt phẳng đáy và $SA = 2a$. Thể tích khối chóp đã cho bằng:",
            "options": [
                ("A", "$\\frac{a^3\\sqrt{3}}{3}$"),
                ("B", "$a^3\\sqrt{3}$"),
                ("C", "$\\frac{2a^3\\sqrt{3}}{3}$"),
                ("D", "$\\frac{a^3}{3}$")
            ],
            "correct": "A"
        },
        {
            "q": "Câu 9: Trong không gian $Oxyz$, cho đường thẳng $d: \\frac{x - 1}{2} = \\frac{y + 1}{-3} = \\frac{z}{1}$. Vectơ chỉ phương của đường thẳng $d$ là:",
            "options": [
                ("A", "$\\vec{u} = (1; -1; 0)$"),
                ("B", "$\\vec{u} = (2; -3; 1)$"),
                ("C", "$\\vec{u} = (2; 3; 1)$"),
                ("D", "$\\vec{u} = (-1; 1; 0)$")
            ],
            "correct": "B"
        },
        {
            "q": "Câu 10: Cho hình lập phương $ABCD.A'B'C'D'$. Góc giữa hai đường thẳng $A'B$ và $B'C'$ bằng:",
            "options": [("A", "$30^\\circ$"), ("B", "$45^\\circ$"), ("C", "$60^\\circ$"), ("D", "$90^\\circ$")],
            "correct": "C"
        },
        {
            "q": "Câu 11: Cho cấp số cộng $(u_n)$ có $u_1 = 3$ và công sai $d = 4$. Giá trị của số hạng thứ năm $u_5$ bằng:",
            "options": [("A", "15"), ("B", "19"), ("C", "23"), ("D", "12")],
            "correct": "B"
        },
        {
            "q": "Câu 12: Một hộp chứa 5 quả cầu màu xanh và 4 quả cầu màu đỏ. Chọn ngẫu nhiên đồng thời 2 quả cầu. Xác suất để chọn được 2 quả cầu cùng màu là:",
            "options": [
                ("A", "$\\frac{4}{9}$"),
                ("B", "$\\frac{5}{9}$"),
                ("C", "$\\frac{1}{3}$"),
                ("D", "$\\frac{2}{9}$")
            ],
            "correct": "A"
        }
    ]

    STANDARD_PART2 = [
        {
            "q": "Câu 1: Cho hàm số $y = f(x) = \\frac{2x - 1}{x + 1}$.",
            "items": [
                ("a", "Tập xác định của hàm số là $D = \\mathbb{R} \\setminus \\{-1\\}$.", True),
                ("b", "Đạo hàm của hàm số là $f'(x) = \\frac{3}{(x + 1)^2}$ với mọi $x \\neq -1$.", True),
                ("c", "Hàm số nghịch biến trên từng khoảng xác định.", False),
                ("d", "Đồ thị hàm số có tiệm cận đứng $x = -1$ và tiệm cận ngang $y = 2$.", True)
            ]
        },
        {
            "q": "Câu 2: Một chất điểm chuyển động theo phương trình vận tốc $v(t) = 3t^2 - 6t + 4\\text{ (m/s)}$, với $t \\ge 0$ tính bằng giây.",
            "items": [
                ("a", "Vận tốc tức thời nhỏ nhất của chất điểm bằng $1\\text{ m/s}$.", True),
                ("b", "Gia tốc tức thời của chất điểm tại thời điểm $t$ là $a(t) = 6t - 6\\text{ (m/s}^2\\text{)}$.", True),
                ("c", "Tại thời điểm $t = 2\\text{ s}$, gia tốc của chất điểm bằng $12\\text{ m/s}^2$.", False),
                ("d", "Quãng đường chất điểm đi được từ thời điểm $t = 0$ đến thời điểm $t = 3\\text{ s}$ là $15\\text{ m}$.", True)
            ]
        },
        {
            "q": "Câu 3: Trong không gian $Oxyz$, cho ba điểm $A(1; 0; 0), B(0; 2; 0), C(0; 0; 3)$ và mặt phẳng $(P): 6x + 3y + 2z - 6 = 0$.",
            "items": [
                ("a", "Phương trình mặt phẳng $(ABC)$ theo đoạn chắn là $\\frac{x}{1} + \\frac{y}{2} + \\frac{z}{3} = 1$.", True),
                ("b", "Mặt phẳng $(P)$ đi qua ba điểm $A, B, C$.", True),
                ("c", "Một vectơ pháp tuyến của mặt phẳng $(P)$ là $\\vec{n} = (6; 3; 2)$.", True),
                ("d", "Khoảng cách từ gốc tọa độ $O$ đến mặt phẳng $(P)$ bằng $\\frac{6}{7}$.", True)
            ]
        },
        {
            "q": "Câu 4: Cho hàm số bậc ba $y = f(x) = ax^3 + bx^2 + cx + d$ có đồ thị đi qua hai điểm cực trị $A(0; 2)$ và $B(2; -2)$.",
            "items": [
                ("a", "Đồ thị hàm số nhận điểm uốn $I(1; 0)$ làm tâm đối xứng.", True),
                ("b", "Hàm số đồng biến trên khoảng $(0; 2)$.", False),
                ("c", "Giá trị cực đại của hàm số đã cho bằng $2$.", True),
                ("d", "Phương trình $f(x) = 0$ có đúng 3 nghiệm thực phân biệt.", True)
            ]
        }
    ]

    STANDARD_PART3 = [
        {
            "q": "Câu 1: Tìm hệ số góc của tiếp tuyến của đồ thị hàm số $y = x^3 - 3x^2 + 2$ tại điểm có hoành độ $x_0 = 3$.",
            "ans": "9"
        },
        {
            "q": "Câu 2: Cho hình hộp chữ nhật $ABCD.A'B'C'D'$ có $AB = 3, AD = 4, AA' = 5$. Tính khoảng cách giữa hai đường thẳng chéo nhau $AB$ và $C'D'$.",
            "ans": "5"
        },
        {
            "q": "Câu 3: Tìm giá trị nhỏ nhất của hàm số $y = \\frac{x - 2}{x + 1}$ trên đoạn $[0; 2]$.",
            "ans": "-2"
        },
        {
            "q": "Câu 4: Cho hàm số $y = f(x)$ có đạo hàm $f'(x) = x^2 - 4x + 3$. Điểm cực tiểu của hàm số đã cho là $x$ bằng bao nhiêu?",
            "ans": "3"
        },
        {
            "q": "Câu 5: Trong không gian $Oxyz$, cho mặt phẳng $(P): 2x - 2y + z + 5 = 0$ và điểm $A(1; 2; 1)$. Tính khoảng cách từ điểm $A$ đến mặt phẳng $(P)$.",
            "ans": "2"
        },
        {
            "q": "Câu 6: Một đội tuyển học sinh giỏi gồm 20 học sinh nam và 15 học sinh nữ. Chọn ngẫu nhiên 3 học sinh để thành lập ban đại diện. Tính xác suất để trong 3 học sinh được chọn có ít nhất 1 học sinh nữ. (Làm tròn kết quả đến chữ số thập phân thứ hai).",
            "ans": "0.82"
        }
    ]

    STANDARD_PART4 = {
        "title": "PHẦN IV (1,0 điểm). TỰ LUẬN (Tùy chọn - Dành cho đề có phần tự luận)",
        "instruction": "Thí sinh trình bày lời giải chi tiết cho câu hỏi dưới đây:",
        "q": "Câu 1: Cho phương trình bậc hai $x^2 - (m + 3)x + 2m + 2 = 0$ (với $x$ là ẩn số, $m$ là tham số thực).\n"
             "a) Giải phương trình khi $m = 1$.\n"
             "b) Tìm tất cả các giá trị của tham số $m$ để phương trình có hai nghiệm phân biệt $x_1, x_2$ thỏa mãn điều kiện: $x_1^2 + x_2^2 = 10$.",
        "guide": "HƯỚNG DẪN CHẤM & THANG ĐIỂM THAM KHẢO:\n"
                 "• Ý a (0,4 điểm): Khi $m = 1$, phương trình trở thành $x^2 - 4x + 4 = 0 \\Leftrightarrow (x - 2)^2 = 0 \\Leftrightarrow x = 2$ (nghiệm kép).\n"
                 "• Ý b (0,6 điểm):\n"
                 "  - Biệt thức $\\Delta = (m + 3)^2 - 4(2m + 2) = m^2 + 6m + 9 - 8m - 8 = (m - 1)^2$. Để phương trình có hai nghiệm phân biệt thì $\\Delta > 0 \\Leftrightarrow m \\neq 1$ (0,2 điểm).\n"
                 "  - Theo định lý Viète: $x_1 + x_2 = m + 3$ và $x_1 x_2 = 2m + 2$ (0,2 điểm).\n"
                 "  - Ta có: $x_1^2 + x_2^2 = (x_1 + x_2)^2 - 2x_1 x_2 = (m + 3)^2 - 2(2m + 2) = m^2 + 2m + 5$.\n"
                 "    Theo giả thiết: $m^2 + 2m + 5 = 10 \\Leftrightarrow m^2 + 2m - 5 = 0 \\Leftrightarrow m = -1 \\pm \\sqrt{6}$ (thỏa mãn điều kiện $m \\neq 1$) (0,2 điểm)."
    }

    if format == "json":
        # Mẫu JSON chuẩn 22 câu + tự luận
        json_obj = {
            "title": "ĐỀ KIỂM TRA ĐỊNH KỲ CHUẨN BỘ GD&ĐT 2026",
            "subject": "Toán học",
            "grade": "12",
            "duration_minutes": 50,
            "parts": {
                "part1": {
                    "name": "PHẦN I (3,0 điểm). Trắc nghiệm nhiều lựa chọn",
                    "instruction": "Thí sinh trả lời từ câu 1 đến câu 12. Mỗi câu chỉ chọn một phương án.",
                    "questions": [
                        {
                            "id": f"p1_q{idx+1}",
                            "text": item["q"],
                            "options": {k: v for k, v in item["options"]},
                            "answer": item["correct"]
                        }
                        for idx, item in enumerate(STANDARD_PART1)
                    ]
                },
                "part2": {
                    "name": "PHẦN II (4,0 điểm). Trắc nghiệm Đúng / Sai",
                    "instruction": "Thí sinh trả lời từ câu 1 đến câu 4. Trong mỗi ý a, b, c, d, chọn Đúng hoặc Sai.",
                    "questions": [
                        {
                            "id": f"p2_q{idx+1}",
                            "text": item["q"],
                            "items": {
                                lbl: {"text": txt, "answer": is_true}
                                for lbl, txt, is_true in item["items"]
                            }
                        }
                        for idx, item in enumerate(STANDARD_PART2)
                    ]
                },
                "part3": {
                    "name": "PHẦN III (3,0 điểm). Trả lời ngắn",
                    "instruction": "Thí sinh trả lời từ câu 1 đến câu 6. Điền kết quả ngắn.",
                    "questions": [
                        {
                            "id": f"p3_q{idx+1}",
                            "text": item["q"],
                            "answer": item["ans"],
                            "accepted_answers": [item["ans"]]
                        }
                        for idx, item in enumerate(STANDARD_PART3)
                    ]
                },
                "part4": {
                    "name": "PHẦN IV (1,0 điểm). Tự luận",
                    "instruction": STANDARD_PART4["instruction"],
                    "questions": [
                        {
                            "id": "p4_q1",
                            "title": "Câu 1. Giải phương trình và hệ thức Viète",
                            "text": STANDARD_PART4["q"],
                            "rubric": {
                                "max_score": 1.0,
                                "criteria": [
                                    {"name": "Ý a: Giải phương trình khi m = 1", "points": 0.4},
                                    {"name": "Ý b: Tìm điều kiện Δ và định lý Viète", "points": 0.4},
                                    {"name": "Ý b: Giải phương trình tìm m và kết luận", "points": 0.2}
                                ],
                                "sample_answer": STANDARD_PART4["guide"]
                            }
                        }
                    ]
                }
            }
        }
        content = json.dumps(json_obj, ensure_ascii=False, indent=2)
        return Response(
            content=content.encode("utf-8"),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="mau_de_thi_gdpt2026.json"'}
        )

    elif format == "docx":
        # Ưu tiên trả về file mẫu chuẩn đã được nhúng sẵn 134 công thức Word Equation (OMML) gốc
        static_sample_docx = Path(__file__).parent.parent / "resources" / "mau_de_thi_gdpt2026.docx"
        if static_sample_docx.exists():
            return FileResponse(
                path=str(static_sample_docx),
                media_type="application/vnd.openxmlformats-officedoc.wordprocessingml.document",
                filename="mau_de_thi_gdpt2026.docx"
            )

        # Mẫu Word (.docx) chuẩn 22 câu + tự luận (dự phòng tạo động)
        import docx
        from docx.shared import Pt, RGBColor
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        
        doc = docx.Document()
        
        # Tiêu đề trường/sở
        p_head = doc.add_paragraph()
        p_head.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run_h1 = p_head.add_run("SỞ GD&ĐT TÂY NINH - TRƯỜNG THPT LONG CANG\n")
        run_h1.bold = True
        run_h1.font.size = Pt(13)
        run_h2 = p_head.add_run("ĐỀ KIỂM TRA ĐỊNH KỲ (CHUẨN CẤU TRÚC BỘ GD&ĐT 2026)\n")
        run_h2.bold = True
        run_h2.font.size = Pt(15)
        run_h3 = p_head.add_run("Môn: TOÁN HỌC - Lớp: 12 (Thời gian làm bài: 50 phút)\n")
        run_h3.font.size = Pt(12)
        run_h3.font.italic = True
        
        doc.add_paragraph("─" * 45).alignment = WD_ALIGN_PARAGRAPH.CENTER
        
        # BẢNG HƯỚNG DẪN ĐÁNH DẤU ĐÁP ÁN CHO GIÁO VIÊN
        table_guide = doc.add_table(rows=1, cols=1)
        table_guide.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cell = table_guide.cell(0, 0)
        p_guide = cell.paragraphs[0]
        r_g_title = p_guide.add_run("📌 QUY ƯỚC ĐÁNH DẤU ĐÁP ÁN KHI SOẠN ĐỀ CHO HỆ THỐNG:\n")
        r_g_title.bold = True
        r_g_title.font.size = Pt(11)

        p_guide.add_run("• ")
        r_p1_lbl = p_guide.add_run("Phần I (12 câu Trắc nghiệm nhiều lựa chọn): ")
        r_p1_lbl.bold = True
        p_guide.add_run("Phương án đúng được ")
        r_p1_red = p_guide.add_run("TÔ MÀU ĐỎ")
        r_p1_red.bold = True
        r_p1_red.font.color.rgb = RGBColor(255, 0, 0)
        p_guide.add_run(". Tuyệt đối KHÔNG đánh chữ [Đúng] vào các đáp án.\n")

        p_guide.add_run("• ")
        r_p2_lbl = p_guide.add_run("Phần II (4 câu Trắc nghiệm Đúng / Sai): ")
        r_p2_lbl.bold = True
        p_guide.add_run("Ý nào ")
        r_p2_d = p_guide.add_run("ĐÚNG thì TÔ MÀU ĐỎ")
        r_p2_d.bold = True
        r_p2_d.font.color.rgb = RGBColor(255, 0, 0)
        p_guide.add_run(", ý nào ")
        r_p2_s = p_guide.add_run("SAI thì để MÀU ĐEN bình thường")
        r_p2_s.bold = True
        p_guide.add_run(". Tuyệt đối KHÔNG đánh chữ (Đúng) hoặc (Sai) vào các đáp án.\n")

        p_guide.add_run("• ")
        r_p3_lbl = p_guide.add_run("Phần III (6 câu Trả lời ngắn): ")
        r_p3_lbl.bold = True
        p_guide.add_run("Dưới mỗi câu ghi dòng ")
        r_p3_box = p_guide.add_run("Đáp án: <kết quả>")
        r_p3_box.bold = True
        p_guide.add_run(" bằng chữ màu đen bình thường (")
        r_p3_note = p_guide.add_run("KHÔNG CẦN TÔ ĐỎ ĐÁP ÁN")
        r_p3_note.bold = True
        p_guide.add_run(").\n")

        p_guide.add_run("• ")
        r_p4_lbl = p_guide.add_run("Phần IV (Tự luận tùy chọn): ")
        r_p4_lbl.bold = True
        p_guide.add_run("Ghi đề bài tự luận và lời giải/thang điểm tham khảo ở cuối đề (nếu đề thi có phần tự luận).")

        doc.add_paragraph()

        # ================= PHẦN I (12 CÂU) =================
        doc.add_heading("PHẦN I (3,0 điểm). Thí sinh trả lời từ câu 1 đến câu 12. Mỗi câu hỏi thí sinh chỉ chọn một phương án.", level=2)
        for item in STANDARD_PART1:
            p_q = doc.add_paragraph()
            _append_text_and_math_to_docx_p(p_q, item["q"])
            for key, opt_text in item["options"]:
                p_opt = doc.add_paragraph()
                is_correct = (key == item["correct"])
                r_key = p_opt.add_run(f"{key}. ")
                if is_correct:
                    r_key.bold = True
                    r_key.font.color.rgb = RGBColor(255, 0, 0)
                _append_text_and_math_to_docx_p(p_opt, opt_text, is_red=is_correct, bold=is_correct)
        
        # ================= PHẦN II (4 CÂU) =================
        doc.add_heading("PHẦN II (4,0 điểm). Thí sinh trả lời từ câu 1 đến câu 4. Trong mỗi ý a), b), c), d) ở mỗi câu, thí sinh chọn đúng hoặc sai.", level=2)
        for item in STANDARD_PART2:
            p_q = doc.add_paragraph()
            _append_text_and_math_to_docx_p(p_q, item["q"])
            for label, sub_text, is_true in item["items"]:
                p_sub = doc.add_paragraph()
                r_lbl = p_sub.add_run(f"{label}) ")
                if is_true:
                    r_lbl.bold = True
                    r_lbl.font.color.rgb = RGBColor(255, 0, 0)
                _append_text_and_math_to_docx_p(p_sub, sub_text, is_red=is_true, bold=is_true)

        # ================= PHẦN III (6 CÂU) =================
        doc.add_heading("PHẦN III (3,0 điểm). Thí sinh trả lời từ câu 1 đến câu 6. Điền kết quả ngắn.", level=2)
        for item in STANDARD_PART3:
            p_q = doc.add_paragraph()
            _append_text_and_math_to_docx_p(p_q, item["q"])
            p_ans = doc.add_paragraph()
            r_ans = p_ans.add_run(f"Đáp án: {item['ans']}")
            r_ans.bold = True

        # ================= PHẦN IV (TỰ LUẬN TÙY CHỌN) =================
        doc.add_heading(STANDARD_PART4["title"], level=2)
        p_p4_inst = doc.add_paragraph(STANDARD_PART4["instruction"])
        p_p4_inst.runs[0].font.italic = True
        p_q4 = doc.add_paragraph()
        _append_text_and_math_to_docx_p(p_q4, STANDARD_PART4["q"])
        p_p4_guide = doc.add_paragraph()
        _append_text_and_math_to_docx_p(p_p4_guide, STANDARD_PART4["guide"])
        for r in p_p4_guide.runs:
            r.font.italic = True

        # ================= MỤC CUỐI ĐỀ: CHÚ Ý QUAN TRỌNG =================
        doc.add_paragraph("─" * 45).alignment = WD_ALIGN_PARAGRAPH.CENTER
        table_note = doc.add_table(rows=1, cols=1)
        table_note.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cell_note = table_note.cell(0, 0)
        p_note = cell_note.paragraphs[0]
        r_n_title = p_note.add_run("📌 CHÚ Ý QUAN TRỌNG KHI NẠP ĐỀ LÊN HỆ THỐNG:\n")
        r_n_title.bold = True
        r_n_title.font.size = Pt(11)
        
        r_n1_lbl = p_note.add_run("1. Đề không cần chuyển LaTeX: ")
        r_n1_lbl.bold = True
        p_note.add_run("Hệ thống nhận dạng trực tiếp file Word (.docx) thông thường (dùng MathType, Word Equation hoặc ký hiệu chỉ số), tự động nhận diện đúng 100% câu hỏi, các phương án, đáp án đúng (tô màu đỏ), công thức và hình vẽ minh họa.\n")
        
        r_n2_lbl = p_note.add_run("2. Phím tắt Toggle TeX (Alt + \\): ")
        r_n2_lbl.bold = True
        p_note.add_run("Nếu muốn công thức MathType chuyển sang dạng LaTeX siêu nhẹ và sắc nét nhất, chỉ cần bôi đen và nhấn tổ hợp phím Alt + \\ (hoặc nút Toggle TeX trên thanh MathType trong Word).\n")
        
        r_n3_lbl = p_note.add_run("3. Phím tắt soạn thảo tiện lợi trong Word: ")
        r_n3_lbl.bold = True
        p_note.add_run("Gõ công thức Toán: Alt + = | Chỉ số dưới Hóa học (H₂SO₄, CO₂): Ctrl + = | Chỉ số trên (ion Fe³⁺, số mũ x²): Ctrl + Shift + =.")

        buf = io.BytesIO()
        doc.save(buf)
        buf.seek(0)
        
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedoc.wordprocessingml.document",
            headers={"Content-Disposition": 'attachment; filename="mau_de_thi_gdpt2026.docx"'}
        )

    else:
        # Mẫu TXT chuẩn 22 câu + tự luận
        txt_lines = [
            "SỞ GD&ĐT TÂY NINH - TRƯỜNG THPT LONG CANG",
            "ĐỀ KIỂM TRA ĐỊNH KỲ (CHUẨN CẤU TRÚC BỘ GD&ĐT 2026)",
            "Môn: TOÁN HỌC - Lớp: 12 - Thời gian làm bài: 50 phút",
            "",
            "📌 QUY ƯỚC SOẠN ĐỀ CHO HỆ THỐNG:",
            "- File Word (.docx): Đáp án đúng chỉ cần TÔ MÀU ĐỎ (không ghi chữ Đúng hay Sai). Phần III ghi 'Đáp án: <số>' màu đen bình thường.",
            "- Mẹo Toggle TeX (Alt + \\): Bấm Alt + \\ trong Word có MathType để chuyển công thức sang mã LaTeX siêu nhẹ.",
            "- File Text (.txt): Đánh dấu * sau phương án đúng của Phần I; ghi (Đúng) hoặc (Sai) ở Phần II; Phần III ghi 'Đáp án: <số>'.",
            "",
            "PHẦN I (3.0 điểm). Trắc nghiệm nhiều lựa chọn (Câu 1 đến Câu 12)."
        ]

        for item in STANDARD_PART1:
            txt_lines.append(item["q"])
            for key, opt_text in item["options"]:
                star = " *" if key == item["correct"] else ""
                txt_lines.append(f"{key}. {opt_text}{star}")
            txt_lines.append("")

        txt_lines.append("PHẦN II (4.0 điểm). Trắc nghiệm Đúng / Sai (Câu 1 đến Câu 4).")
        for item in STANDARD_PART2:
            txt_lines.append(item["q"])
            for label, sub_text, is_true in item["items"]:
                status = "(Đúng)" if is_true else "(Sai)"
                txt_lines.append(f"{label}) {sub_text} {status}")
            txt_lines.append("")

        txt_lines.append("PHẦN III (3.0 điểm). Trả lời ngắn (Câu 1 đến Câu 6).")
        for item in STANDARD_PART3:
            txt_lines.append(item["q"])
            txt_lines.append(f"Đáp án: {item['ans']}")
            txt_lines.append("")

        txt_lines.append(STANDARD_PART4["title"])
        txt_lines.append(STANDARD_PART4["instruction"])
        txt_lines.append(STANDARD_PART4["q"])
        txt_lines.append("")
        txt_lines.append(STANDARD_PART4["guide"])
        txt_lines.append("")
        txt_lines.append("──────────────────────────────────────────────")
        txt_lines.append("📌 CHÚ Ý QUAN TRỌNG KHI NẠP ĐỀ LÊN HỆ THỐNG:")
        txt_lines.append("1. Đề không cần chuyển LaTeX: Hệ thống tự động nhận dạng trực tiếp file Word (.docx) thông thường đúng 100% câu hỏi, các phương án, đáp án đúng (tô màu đỏ), công thức và hình vẽ.")
        txt_lines.append("2. Phím tắt Toggle TeX (Alt + \\): Trong Word có MathType, nhấn tổ hợp phím Alt + \\ để chuyển nhanh công thức sang LaTeX siêu nhẹ và sắc nét.")
        txt_lines.append("3. Phím tắt Word hữu ích: Alt + = (công thức Toán); Ctrl + = (chỉ số dưới Hóa học: H₂SO₄); Ctrl + Shift + = (chỉ số trên: Fe³⁺, x²).")

        txt_content = "\n".join(txt_lines)
        return Response(
            content=txt_content.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="mau_soan_de_thi.txt"'}
        )


def _ensure_part_structure(exam_data: dict):
    """Đảm bảo cấu trúc JSON đủ các phần và tự động sinh id cho các câu hỏi nếu thiếu."""
    parts = exam_data.setdefault("parts", {})

    p1 = parts.setdefault("part1", {})
    p1.setdefault("name", "Phần I: Trắc nghiệm nhiều lựa chọn")
    p1.setdefault("instruction", "Chọn đáp án đúng duy nhất (A, B, C hoặc D) cho mỗi câu sau.")
    p1.setdefault("questions", [])

    p2 = parts.setdefault("part2", {})
    p2.setdefault("name", "Phần II: Trắc nghiệm Đúng / Sai")
    p2.setdefault("instruction", "Trong mỗi câu, xét tính Đúng (Đ) hoặc Sai (S) của mỗi ý (A), (B), (C), (D).")
    p2.setdefault("questions", [])

    p3 = parts.setdefault("part3", {})
    p3.setdefault("name", "Phần III: Trả lời ngắn")
    p3.setdefault("instruction", "Điền đáp án vào ô trống. Chỉ ghi kết quả (số hoặc biểu thức đơn giản nhất).")
    p3.setdefault("questions", [])

    p4 = parts.setdefault("part4", {})
    p4.setdefault("name", "Phần IV: Tự luận tự chọn")
    p4.setdefault("instruction", "Chọn MỘT trong các câu dưới đây để làm. Trình bày đầy đủ các bước giải.")
    p4.setdefault("questions", [])

    # Tự động gán id cho các câu hỏi nếu chưa có
    for part_key, prefix in [("part1", "p1_q"), ("part2", "p2_q"), ("part3", "p3_q"), ("part4", "p4_q")]:
        for i, q in enumerate(parts.get(part_key, {}).get("questions", []), 1):
            if not q.get("id"):
                q["id"] = f"{prefix}{i}"


@router.post("/upload-image")
async def upload_question_image(file: UploadFile = File(...)):
    """Tải lên hình ảnh minh họa cho câu hỏi (đồ thị, bảng biến thiên, mạch điện Lý, cấu trúc Hóa, sơ đồ Sinh)."""
    allowed_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp"}
    filename = file.filename or "image.png"
    ext = Path(filename).suffix.lower()
    if ext not in allowed_exts:
        ext = ".png"
    
    upload_dir = STATIC_DIR / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    
    unique_name = f"img_{uuid.uuid4().hex[:12]}{ext}"
    target_path = upload_dir / unique_name
    
    content = await file.read()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(400, "Dung lượng ảnh vượt quá 15MB!")
        
    target_path.write_bytes(content)
    
    # Tạo Base64 Data URI để nhúng trực tiếp và lưu trữ vĩnh viễn trong file JSON
    base64_url = store_exam_image(content, ext)
    return {
        "success": True,
        "url": base64_url,
        "image_url": base64_url,
        "filename": unique_name
    }

