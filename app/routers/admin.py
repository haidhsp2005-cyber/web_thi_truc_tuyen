"""
Admin Router - Quản lý API keys và xem kết quả học sinh
"""
from typing import Optional, List, Dict
from fastapi import APIRouter, HTTPException, Request, Response, Depends, Query, Form
from fastapi.responses import HTMLResponse
from ..database import (
    get_all_submissions, get_submission, get_config, set_config, load_exam,
    delete_submission, delete_all_submissions, delete_submissions_batch,
    get_all_users, create_user, update_user_password, delete_user, update_user_role, update_user_info,
    get_user_by_username, hash_password, export_full_backup, import_full_backup,
    export_users_backup, import_users_backup
)
import io, json
from datetime import datetime
from fastapi import UploadFile, File
from fastapi.responses import StreamingResponse
from ..services.key_rotator import get_key_manager, init_key_manager
from ..services.auth_service import (
    verify_admin_credentials, get_admin_token, get_user_token,
    is_authenticated_admin, require_admin, get_current_user_from_request,
    invalidate_auth_cache
)
from ..services.export_service import (
    export_student_exam_print_html,
    export_class_submissions_print_html,
    export_clean_exam_print_html,
    export_exam_answers_print_html
)
from ..models import (
    APIKeyRequest, AdminLoginRequest,
    CreateUserRequest, ChangePasswordRequest, DeleteUserRequest, UpdateRoleRequest, UpdateUserInfoRequest,
    DeleteBatchSubmissionsRequest, UpdateEssayScoreRequest
)
import logging

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"])


# ===================== AUTHENTICATION & USERS =====================

@router.post("/login")
async def admin_login(req: AdminLoginRequest, response: Response):
    """Xác thực tài khoản Admin/Giáo viên và thiết lập cookie phiên."""
    is_valid, user_data = verify_admin_credentials(req.username, req.password)
    if is_valid and user_data:
        p_hash = user_data.get("password_hash") or hash_password(req.password)
        token = get_user_token(user_data["username"], p_hash)
        response.set_cookie(
            key="admin_token",
            value=token,
            max_age=86400 * 7,  # 7 ngày
            httponly=True,
            samesite="lax",
            path="/"
        )
        logger.info(f"Đăng nhập thành công: {req.username} (role={user_data.get('role', 'teacher')})")
        return {
            "success": True,
            "message": f"Đăng nhập thành công! Chào mừng {user_data.get('full_name') or user_data['username']}",
            "redirect": "/admin",
            "user": {
                "username": user_data["username"],
                "full_name": user_data.get("full_name", ""),
                "role": user_data.get("role", "teacher"),
                "is_protected": user_data.get("is_protected", False),
                "subject": user_data.get("subject", "")
            }
        }
    
    logger.warning(f"Đăng nhập thất bại với username: {req.username}")
    raise HTTPException(status_code=401, detail="Tên đăng nhập hoặc mật khẩu không chính xác!")


@router.post("/logout")
@router.get("/logout")
async def admin_logout(response: Response):
    """Đăng xuất tài khoản Admin và xoá cookie."""
    response.delete_cookie(key="admin_token", path="/")
    return {"success": True, "message": "Đã đăng xuất thành công!", "redirect": "/admin/login"}


@router.get("/me")
async def get_current_admin(request: Request, response: Response):
    """Kiểm tra trạng thái đăng nhập của Admin / Giáo viên (luôn đồng bộ phân quyền mới nhất từ CSDL)."""
    user = get_current_user_from_request(request, refresh=True)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return {
        "logged_in": user is not None,
        "user": user
    }


@router.get("/users")
async def list_users(request: Request, response: Response):
    """
    Lấy danh sách tài khoản.
    - Quản trị viên (admin): Thấy toàn bộ danh sách tài khoản (admin + tất cả giáo viên).
    - Giáo viên (không phải admin): Để bảo mật, chỉ thấy đúng tài khoản của chính mình.
    """
    current_user = get_current_user_from_request(request, refresh=True)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    users = get_all_users()
    if not current_user:
        return {"success": True, "users": [], "total": 0}

    is_super_admin = bool(
        current_user.get("is_protected") or current_user.get("username", "").lower() == "admin"
    )
    if not is_super_admin:
        my_username = (current_user.get("username") or "").lower()
        users = [u for u in users if (u.get("username") or "").lower() == my_username]

    return {"success": True, "users": users, "total": len(users)}


@router.post("/users/create")
async def create_new_user(req: CreateUserRequest, request: Request):
    """Tạo tài khoản giáo viên mới (chỉ thực hiện được khi đã đăng nhập vào Trang Quản Trị)."""
    current_user = get_current_user_from_request(request, refresh=True)
    if not current_user:
        raise HTTPException(
            status_code=401,
            detail="Vui lòng đăng nhập vào trang quản trị để tạo tài khoản giáo viên mới!"
        )

    is_super_admin = bool(
        current_user and (current_user.get("is_protected") or current_user.get("username", "").lower() == "admin")
    )
    is_admin = (current_user.get("role") or "").strip().lower() == "admin" or is_super_admin
    if not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Chỉ có tài khoản Quản trị viên mới có quyền tạo tài khoản giáo viên mới!"
        )

    # Super admin hoặc Quản trị viên đều có thể tạo tài khoản Giáo viên hoặc Quản trị viên
    req_role = (req.role or "teacher").strip().lower()
    user_role = req_role if req_role in ("admin", "teacher") else "teacher"

    try:
        new_u = create_user(
            username=req.username,
            password=req.password,
            full_name=req.full_name or "",
            role=user_role,
            subject=req.subject or ""
        )
        invalidate_auth_cache()
        role_label = "Quản trị viên" if user_role == "admin" else "Giáo viên"
        return {
            "success": True,
            "message": f"Tạo tài khoản {role_label} '{new_u['username']}' thành công! Môn phụ trách: {new_u.get('subject','')}",
            "user": new_u
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi khi tạo user: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi khi tạo tài khoản: {e}")


@router.post("/users/update-info")
async def update_user_information(req: UpdateUserInfoRequest, request: Request):
    """
    Cập nhật thông tin giáo viên (họ và tên, môn học phụ trách, vai trò).
    - Quản trị viên (admin / super admin): có quyền cập nhật thông tin của bất kỳ giáo viên nào.
    - Giáo viên: có thể tự cập nhật họ tên của chính mình.
    """
    current_user = get_current_user_from_request(request, refresh=True)
    if not current_user:
        raise HTTPException(
            status_code=401,
            detail="Vui lòng đăng nhập vào trang quản trị để thực hiện thao tác này!"
        )

    my_username = (current_user.get("username") or "").lower()
    target_username = req.username.strip().lower()

    is_super_admin = bool(
        current_user.get("is_protected") or current_user.get("username", "").lower() == "admin"
    )
    is_admin = (current_user.get("role") or "").strip().lower() == "admin" or is_super_admin

    if not is_admin and my_username != target_username:
        raise HTTPException(
            status_code=403,
            detail="Bạn chỉ có quyền cập nhật thông tin tài khoản của chính mình!"
        )

    allowed_subject = req.subject if is_admin else None
    allowed_role = req.role if is_super_admin else None

    try:
        updated = update_user_info(
            username=target_username,
            full_name=req.full_name,
            subject=allowed_subject,
            role=allowed_role
        )
        invalidate_auth_cache()
        return {
            "success": True,
            "message": f"Cập nhật thông tin giáo viên '{target_username}' thành công!",
            "user": updated
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi cập nhật thông tin user: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi khi cập nhật thông tin: {e}")


@router.post("/users/change-password")
async def change_password(req: ChangePasswordRequest, request: Request):
    """
    Đổi mật khẩu tài khoản (kể cả admin và giáo viên).
    - Yêu cầu người dùng phải đăng nhập vào trang quản trị.
    - Yêu cầu mật khẩu hiện tại (old_password) để đảm bảo an toàn.
    """
    current_user = get_current_user_from_request(request)
    if not current_user:
        raise HTTPException(
            status_code=401,
            detail="Vui lòng đăng nhập vào trang quản trị để thực hiện đổi mật khẩu!"
        )

    clean_username = req.username.strip()
    if not clean_username:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên tài khoản!")
    
    if not req.new_password or len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="Mật khẩu mới phải có ít nhất 6 ký tự!")

    is_admin = current_user.get("role") == "admin" or current_user.get("username", "").lower() == "admin"
    
    # Giáo viên chỉ được đổi mật khẩu cho chính mình; admin có thể đổi mật khẩu cho bất kỳ ai
    if not is_admin and current_user.get("username", "").lower() != clean_username.lower():
        raise HTTPException(
            status_code=403,
            detail="Bạn chỉ có thể đổi mật khẩu cho tài khoản của chính mình!"
        )

    # Nếu không phải admin đổi hộ người khác -> bắt buộc xác thực old_password
    if not (is_admin and current_user["username"].lower() != clean_username.lower()):
        if not req.old_password:
            raise HTTPException(status_code=400, detail="Vui lòng nhập mật khẩu hiện tại để xác thực!")
        is_valid, _ = verify_admin_credentials(clean_username, req.old_password)
        if not is_valid:
            raise HTTPException(status_code=401, detail="Mật khẩu hiện tại không chính xác!")

    try:
        update_user_password(clean_username, req.new_password)
        invalidate_auth_cache()
        return {"success": True, "message": f"Đổi mật khẩu cho tài khoản '{clean_username}' thành công!"}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi khi đổi mật khẩu: {e}")
        raise HTTPException(status_code=500, detail="Lỗi máy chủ khi đổi mật khẩu!")


@router.post("/users/delete")
@router.delete("/users/{username}")
async def remove_user(request: Request, username: str = None, req: DeleteUserRequest = None):
    """
    Xóa tài khoản giáo viên.
    CHỈ CÓ TÀI KHOẢN ADMIN MỚI CÓ QUYỀN XÓA TÀI KHOẢN.
    KHÔNG BAO GIỜ CHO PHÉP XÓA TÀI KHOẢN ADMIN MẶC ĐỊNH.
    """
    current_user = get_current_user_from_request(request)
    is_super_admin = bool(
        current_user and (current_user.get("is_protected") or current_user.get("username", "").lower() == "admin")
    )
    if not is_super_admin:
        raise HTTPException(
            status_code=403,
            detail="Quyền bị từ chối: Chỉ có tài khoản Quản trị viên chính (admin) mới có quyền xóa tài khoản!"
        )

    target = ""
    if req and req.username:
        target = req.username.strip()
    elif username:
        target = username.strip()

    if not target:
        raise HTTPException(status_code=400, detail="Vui lòng cung cấp tên tài khoản cần xóa!")

    if target.lower() == "admin":
        raise HTTPException(status_code=403, detail="Tài khoản 'admin' là tài khoản mặc định và KHÔNG THỂ XÓA!")

    # Kiểm tra tài khoản đích
    target_u = get_user_by_username(target)
    if not target_u:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản cần xóa!")
    if target_u.get("is_protected") or target_u.get("username", "").lower() == "admin":
        raise HTTPException(status_code=403, detail="Tài khoản Quản trị viên hệ thống là bất khả xâm phạm và KHÔNG THỂ XÓA!")
    # Người dùng được phân quyền quản trị không thể xóa tài khoản quản trị khác
    if current_user.get("username", "").lower() != "admin" and target_u.get("role") == "admin":
        raise HTTPException(status_code=403, detail="Bạn không có quyền xóa tài khoản của Quản trị viên khác!")

    try:
        delete_user(target)
        invalidate_auth_cache()
        return {"success": True, "message": f"Đã xóa tài khoản '{target}' thành công!"}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi khi xóa user: {e}")
        raise HTTPException(status_code=500, detail="Lỗi máy chủ khi xóa tài khoản!")


@router.post("/users/update-role")
async def change_user_role(req: UpdateRoleRequest, request: Request):
    """
    Phân quyền vai trò người dùng (Giáo viên hoặc Quản trị viên).
    CHỈ CÓ TÀI KHOẢN ADMIN CHÍNH (admin) MỚI CÓ QUYỀN ĐỔI VAI TRÒ.
    """
    current_user = get_current_user_from_request(request, refresh=True)
    is_super_admin = bool(
        current_user and (current_user.get("is_protected") or current_user.get("username", "").lower() == "admin")
    )
    if not is_super_admin:
        raise HTTPException(
            status_code=403,
            detail="Chỉ Quản trị viên chính (admin) mới có quyền phân quyền vai trò tài khoản!"
        )

    try:
        update_user_role(req.username, req.role)
        invalidate_auth_cache()
        role_vn = "Quản trị viên" if req.role.lower() == "admin" else "Giáo viên"
        return {"success": True, "message": f"Đã chuyển vai trò tài khoản '{req.username}' thành '{role_vn}' thành công!"}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi khi đổi vai trò user: {e}")
        raise HTTPException(status_code=500, detail="Lỗi máy chủ khi cập nhật vai trò!")


@router.get("/users/backup/download")
async def download_users_backup(request: Request):
    """
    Tải file JSON sao lưu danh sách tài khoản (chỉ dành cho Quản trị viên).
    """
    current_user = get_current_user_from_request(request)
    if not current_user or (current_user.get("role") != "admin" and current_user.get("username", "").lower() != "admin"):
        raise HTTPException(status_code=403, detail="Chỉ có Quản trị viên (admin) mới có quyền sao lưu tài khoản!")

    backup_data = export_users_backup()
    content_bytes = json.dumps(backup_data, ensure_ascii=False, indent=2).encode("utf-8")
    now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"sao_luu_tai_khoan_{now_str}.json"

    return StreamingResponse(
        io.BytesIO(content_bytes),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@router.post("/users/backup/restore")
async def restore_users_backup(request: Request, file: UploadFile = File(...)):
    """
    Khôi phục danh sách tài khoản từ file sao lưu JSON (chỉ dành cho Quản trị viên).
    """
    current_user = get_current_user_from_request(request)
    if not current_user or (current_user.get("role") != "admin" and current_user.get("username", "").lower() != "admin"):
        raise HTTPException(status_code=403, detail="Chỉ có Quản trị viên (admin) mới có quyền khôi phục tài khoản!")

    try:
        content = await file.read()
        backup_data = json.loads(content.decode("utf-8"))
        res = import_users_backup(backup_data)
        invalidate_auth_cache()
        msg = f"Khôi phục tài khoản thành công: Thêm mới {res['restored']} tài khoản, cập nhật {res['updated']} tài khoản!"
        return {
            "success": True,
            "message": msg,
            "details": res
        }
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="File tải lên không phải định dạng JSON hợp lệ!")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Lỗi khi khôi phục tài khoản: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi máy chủ khi khôi phục tài khoản: {str(e)}")


# ===================== QUẢN LÝ API KEYS =====================

@router.get("/keys/status")
async def get_keys_status():
    """Lấy trạng thái tất cả API keys."""
    try:
        manager = get_key_manager()
        # Đồng bộ từ CSDL Supabase
        db_keys = get_config("api_keys", [])
        if db_keys:
            # Bỏ key placeholder nếu đã có key thật
            manager.remove_key("al_key")
            for k in db_keys:
                manager.add_key(k)
        return {
            "keys": manager.get_status(),
            "active_count": manager.active_key_count,
            "total_count": manager.total_key_count
        }
    except RuntimeError:
        db_keys = get_config("api_keys", [])
        if db_keys:
            manager = init_key_manager(db_keys)
            return {
                "keys": manager.get_status(),
                "active_count": manager.active_key_count,
                "total_count": manager.total_key_count
            }
        return {"keys": [], "active_count": 0, "total_count": 0, "message": "Chưa có API key nào!"}


@router.post("/keys/add")
async def add_api_key(req: APIKeyRequest):
    """Thêm API key mới vào pool."""
    key = req.api_key.strip()
    if not key or len(key) < 10:
        raise HTTPException(status_code=400, detail="API key không hợp lệ!")
    
    try:
        manager = get_key_manager()
        manager.add_key(key)
    except RuntimeError:
        # Chưa có manager, tạo mới
        init_key_manager([key])
    
    # Lưu vào config
    existing = get_config("api_keys", [])
    if key not in existing:
        existing.append(key)
        set_config("api_keys", existing)
    
    return {"success": True, "message": f"Đã thêm key thành công! Tổng: {len(existing)} key(s)."}


@router.post("/keys/import-env")
async def import_env_keys(file: Optional[UploadFile] = File(None), env_content: Optional[str] = Form(None)):
    """Đọc file .env hoặc nội dung chuỗi .env, trích xuất tất cả API Key Gemini và lưu vào CSDL."""
    import re as _re
    content = ""
    if env_content and env_content.strip():
        content = env_content
    elif file:
        content_bytes = await file.read()
        content = content_bytes.decode("utf-8", errors="ignore")
    
    if not content or not content.strip():
        raise HTTPException(status_code=400, detail="Vui lòng chọn file .env hoặc nhập nội dung .env!")
    
    found_keys = []
    
    # 1. Quét theo cú pháp key=value của file .env (hỗ trợ GEMINI_API_KEY_1, GEMINI_API_KEY_2, GEMINI_API_KEYS...)
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            var_name, var_val = line.split("=", 1)
            var_name = var_name.strip().upper()
            var_val = var_val.strip().strip("'\"")
            if var_name.startswith("GEMINI_API_KEY") or var_name.startswith("GOOGLE_API_KEY") or "GEMINI" in var_name or "API_KEY" in var_name:
                for item in var_val.split(","):
                    clean = item.strip().strip("'\"")
                    if len(clean) >= 15 and clean not in ("key1_cua_ban", "key2_cua_ban", "key3_cua_ban", "AizaSyYourKey1Here", "AIzaSyYourKey2Here", "AIzaSyYourKey3Here") and clean not in found_keys:
                        found_keys.append(clean)
    
    # 2. Quét regex mở rộng (hỗ trợ cả khóa AIzaSy... và khóa thế hệ mới AQ.Ab8RN...)
    regex_matches = _re.findall(r'(?:AIzaSy|AQ\.)[A-Za-z0-9_\.-]{25,}', content)
    for m in regex_matches:
        m_clean = m.strip().strip("'\"").strip(";")
        if m_clean not in found_keys and "YourKey" not in m_clean:
            found_keys.append(m_clean)
            
    if not found_keys:
        raise HTTPException(status_code=400, detail="Không tìm thấy API Key Gemini hợp lệ nào trong file .env! (Khóa Gemini thường bắt đầu bằng AQ. hoặc AIzaSy...)")
    
    # Nạp vào Key Manager và CSDL Supabase
    try:
        manager = get_key_manager()
    except RuntimeError:
        manager = init_key_manager(found_keys)
        
    existing = get_config("api_keys", [])
    added_count = 0
    for k in found_keys:
        try:
            manager.add_key(k)
        except Exception:
            pass
        if k not in existing:
            existing.append(k)
            added_count += 1
            
    set_config("api_keys", existing)
    
    return {
        "success": True,
        "keys_found": len(found_keys),
        "added_count": added_count,
        "total_active": len(existing),
        "message": f"Thành công! Đã tìm thấy {len(found_keys)} key từ file .env (bổ sung mới {added_count} key). Hiện có tổng cộng {len(existing)} key đang hoạt động."
    }


@router.delete("/keys/remove")
async def remove_api_key(key_suffix: str):
    """Xóa API key khỏi pool."""
    try:
        manager = get_key_manager()
        manager.remove_key(key_suffix)
        
        existing = get_config("api_keys", [])
        existing = [k for k in existing if not k.endswith(key_suffix)]
        set_config("api_keys", existing)
        
        return {"success": True, "message": "Đã xóa key!"}
    except RuntimeError:
        raise HTTPException(status_code=500, detail="Key Manager chưa khởi tạo!")


@router.get("/submissions")
async def get_submissions(request: Request, exam_id: str = None, student_class: str = None, subject: str = None, date: str = None, teacher: str = None):
    """Lấy danh sách bài nộp — Super Admin thấy tất cả, giáo viên chỉ thấy bài nộp đề do chính mình tạo. Hỗ trợ lọc theo môn, đề thi, lớp, ngày nộp và giáo viên tạo."""
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    clean_eid = exam_id.strip() if exam_id and exam_id.strip() and exam_id.strip() != "all" else None
    clean_cls = student_class.strip().upper() if student_class and student_class.strip() and student_class.strip() != "all" else None
    clean_sub = subject.strip().lower() if subject and subject.strip() and subject.strip() != "all" else None
    clean_date = date.strip() if date and date.strip() and date.strip() != "all" else None
    clean_teacher = teacher.strip().lower() if teacher and teacher.strip() and teacher.strip() != "all" else None

    submissions = get_all_submissions(exam_id=clean_eid, student_class=clean_cls, submission_date=clean_date)
    all_exams = _list_exam_files()

    # PHÂN QUYỀN CHẶT CHẼ:
    # 1. Super Admin: Thấy toàn bộ bài thi của toàn trường.
    # 2. Giáo viên (kể cả cùng môn): CHỈ THẤY bài thi thuộc các đề do CHÍNH MÌNH tạo (created_by == username).
    #    Tuyệt đối không thấy bài thi của giáo viên khác, dù dạy cùng một môn.
    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        user_username = (current_user.get('username') or '').strip().lower()
        accessible_ids = {
            e['id'] for e in all_exams 
            if (e.get('created_by') or '').strip().lower() == user_username
        }
        submissions = [
            s for s in submissions 
            if s.get('exam_id') in accessible_ids
            or (s.get('exam_created_by') or '').strip().lower() == user_username
        ]

    # Lọc theo môn học nếu có tham số subject rõ ràng
    if clean_sub:
        subject_exam_ids = {e['id'] for e in all_exams if (e.get('subject') or '').strip().lower() == clean_sub}
        submissions = [s for s in submissions if s.get('exam_id') in subject_exam_ids or (s.get('subject') or '').strip().lower() == clean_sub]

    # Lọc theo giáo viên tạo đề thi nếu có
    if clean_teacher:
        teacher_exam_ids = {e['id'] for e in all_exams if (e.get('created_by') or '').strip().lower() == clean_teacher}
        submissions = [s for s in submissions if s.get('exam_id') in teacher_exam_ids or (s.get('exam_created_by') or '').strip().lower() == clean_teacher]

    return {"submissions": submissions, "total": len(submissions)}


@router.delete("/submissions/{submission_id}")
async def remove_submission(submission_id: str, request: Request):
    """Xóa một bài nộp của học sinh khỏi danh sách (tự động kiểm tra quyền sở hữu đề thi của giáo viên)."""
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    allowed_exam_ids = None
    if current_user and not is_super_admin:
        user_username = (current_user.get('username') or '').strip().lower()
        all_exams = _list_exam_files()
        allowed_exam_ids = list({
            e['id'] for e in all_exams
            if (e.get('created_by') or '').strip().lower() == user_username
        })

    success = delete_submission(submission_id, allowed_exam_ids=allowed_exam_ids)
    if not success:
        raise HTTPException(
            status_code=403 if allowed_exam_ids is not None else 404,
            detail="Không tìm thấy bài nộp hoặc bạn không có quyền xóa bài thi của đề do giáo viên khác tạo!"
        )
    return {"success": True, "message": f"Đã xóa bài nộp của thí sinh ({submission_id}) thành công!"}


@router.post("/submissions/delete-batch")
async def remove_submissions_batch(req: DeleteBatchSubmissionsRequest, request: Request):
    """
    Xóa hàng loạt bài nộp đã chọn (theo bộ lọc của giáo viên/admin).
    TỰ ĐỘNG BẢO VỆ: Nếu là giáo viên, chỉ được phép xóa các bài nộp thuộc đề do chính mình tạo.
    Tuyệt đối không bao giờ làm ảnh hưởng đến bài thi khác!
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Vui lòng đăng nhập trang quản trị!")

    is_super_admin = bool(
        current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'
    )
    allowed_exam_ids = None
    if not is_super_admin:
        user_username = (current_user.get('username') or '').strip().lower()
        all_exams = _list_exam_files()
        allowed_exam_ids = list({
            e['id'] for e in all_exams
            if (e.get('created_by') or '').strip().lower() == user_username
        })

    count = delete_submissions_batch(req.submission_ids, allowed_exam_ids=allowed_exam_ids)
    return {
        "success": True,
        "message": f"Đã xóa thành công {count} bài thi đã chọn! (Không ảnh hưởng đến các bài thi khác)",
        "count": count
    }



@router.delete("/submissions/clear/all")
async def clear_all_submissions(request: Request, exam_id: str = None, subject: str = None):
    """
    Xóa bài nộp theo đề thi hoặc các đề thi của giáo viên.
    TỰ ĐỘNG BẢO VỆ: Nếu là giáo viên, BẮT BUỘC chỉ được xóa các bài nộp thuộc các đề do chính mình tạo.
    Tuyệt đối không bao giờ làm ảnh hưởng đến bài nộp của giáo viên khác (kể cả dạy cùng môn)!
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )

    clean_eid = exam_id.strip() if exam_id and exam_id.strip() and exam_id.strip() != "all" else None
    clean_sub = subject.strip().lower() if subject and subject.strip() and subject.strip() != "all" else None

    all_exams = _list_exam_files()

    if current_user and not is_super_admin:
        # Giáo viên: BẮT BUỘC chỉ xóa trong phạm vi đề thi do chính mình tạo
        accessible_exams = _list_exam_files(current_user)
        accessible_ids = [e['id'] for e in accessible_exams]

        if clean_eid:
            if clean_eid not in accessible_ids:
                raise HTTPException(status_code=403, detail="Bạn không có quyền xóa bài thi của giáo viên khác!")
            count = delete_all_submissions(exam_id=clean_eid)
        elif clean_sub:
            sub_ids = [e['id'] for e in accessible_exams if (e.get('subject') or '').strip().lower() == clean_sub]
            count = delete_all_submissions(exam_ids=sub_ids)
        else:
            # Xóa toàn bộ bài nộp trong phạm vi các đề thuộc sở hữu của giáo viên này
            count = delete_all_submissions(exam_ids=accessible_ids)

        teacher_name = current_user.get('full_name') or current_user.get('username')
        return {
            "success": True,
            "message": f"Đã xóa {count} bài thi thuộc các đề thi của giáo viên {teacher_name}! (Không ảnh hưởng đến đề/bài thi của giáo viên khác)",
            "count": count
        }

    else:
        # Super Admin: có thể xóa theo đề, môn, hoặc toàn bộ
        if clean_eid:
            count = delete_all_submissions(exam_id=clean_eid)
        elif clean_sub:
            sub_ids = [e['id'] for e in all_exams if (e.get('subject') or '').strip().lower() == clean_sub]
            count = delete_all_submissions(exam_ids=sub_ids)
        else:
            count = delete_all_submissions()

        return {"success": True, "message": f"Đã xóa {count} bài thi thành công!", "count": count}


# ===================== CHẤM TỰ LUẬN & ĐIỀU CHỈNH ĐIỂM (PHẦN IV) =====================

@router.get("/submissions/essay/detail/{submission_id}")
async def get_essay_detail(submission_id: str, request: Request):
    """Lấy chi tiết bài thi tự luận (câu hỏi, bài làm của học sinh, đáp án mẫu, kết quả AI) cho giáo viên."""
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    sub = get_submission(submission_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài thi!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        my_exam_ids = {e['id'] for e in _list_exam_files(current_user)}
        if sub.get('exam_id') not in my_exam_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem bài thi của giáo viên khác!")

    exam = load_exam(sub.get("exam_id"))
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy thông tin đề thi tương ứng!")

    p4_questions = exam.get("parts", {}).get("part4", {}).get("questions", [])
    p4_qid = sub.get("part4_question_id") or sub.get("answers", {}).get("part4_question_id")
    
    question = None
    if p4_qid:
        question = next((q for q in p4_questions if q.get("id") == p4_qid), None)
    if not question and p4_questions:
        question = p4_questions[0]

    rubric = question.get("rubric", {}) if question else {}
    sample_answer = (
        rubric.get("sample_answer")
        or (question.get("guide") if question else "")
        or (question.get("solution") if question else "")
        or (question.get("answer") if question else "")
        or ""
    )

    max_score = float(
        (question.get("points") if question else None)
        or rubric.get("max_score")
        or exam.get("scoring", {}).get("part4_total", 1.0)
    )

    part4_ans = sub.get("part4_answer") or sub.get("answers", {}).get("part4_answer", "")
    part4_res = sub.get("part4_result") or {}

    return {
        "success": True,
        "submission_id": submission_id,
        "student_name": sub.get("student_name", ""),
        "student_class": sub.get("student_class", ""),
        "student_stt": sub.get("student_stt", ""),
        "exam_id": sub.get("exam_id", ""),
        "exam_title": exam.get("title", ""),
        "subject": exam.get("subject", ""),
        "grade": str(exam.get("grade", "")),
        "question_id": p4_qid,
        "question_text": question.get("text", "") if question else "Không tìm thấy câu hỏi tự luận",
        "question_image": question.get("image") if question else None,
        "sample_answer": sample_answer,
        "student_answer": part4_ans,
        "max_score": max_score,
        "current_part4_score": float((sub.get("scores") or {}).get("part4_score", 0.0)),
        "total_score": float((sub.get("scores") or {}).get("total_score", 0.0)),
        "part4_result": part4_res,
        "teacher_comment": part4_res.get("teacher_comment", ""),
        "graded_by": part4_res.get("graded_by", "pending")
    }


@router.post("/submissions/essay/update-score")
async def update_essay_score(req: UpdateEssayScoreRequest, request: Request):
    """Giáo viên chấm điểm trực tiếp / điều chỉnh điểm tự luận và lời phê cho học sinh."""
    from ..routers.exam_builder import _list_exam_files
    from ..services.grading_service import calculate_total_score
    from ..database import save_submission, invalidate_submissions_cache

    current_user = get_current_user_from_request(request)
    sub = get_submission(req.submission_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài thi!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        my_exam_ids = {e['id'] for e in _list_exam_files(current_user)}
        if sub.get('exam_id') not in my_exam_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền sửa điểm bài thi của giáo viên khác!")

    exam = load_exam(sub.get("exam_id"))
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi!")

    p4_max = float(exam.get("scoring", {}).get("part4_total", 1.0))
    if req.part4_score < 0 or req.part4_score > p4_max:
        raise HTTPException(status_code=400, detail=f"Điểm tự luận phải từ 0 đến {p4_max} điểm!")

    part4_res = sub.get("part4_result") or {}
    part4_res["score"] = round(req.part4_score, 2)
    part4_res["status"] = "graded"
    part4_res["graded_by"] = "teacher"
    part4_res["teacher_comment"] = (req.teacher_comment or "").strip()
    part4_res["teacher_username"] = current_user.get("username") if current_user else "admin"
    part4_res["teacher_updated_at"] = datetime.now().isoformat()

    p1_res = sub.get("part1_result") or {"score": 0.0, "max_score": 0.0}
    p2_res = sub.get("part2_result") or {"score": 0.0, "max_score": 0.0}
    p3_res = sub.get("part3_result") or {"score": 0.0, "max_score": 0.0}

    new_scores = calculate_total_score(p1_res, p2_res, p3_res, req.part4_score, exam)

    submission_data = {
        "submission_id": sub["submission_id"],
        "student_name": sub.get("student_name", ""),
        "student_class": sub.get("student_class", ""),
        "student_stt": sub.get("student_stt", ""),
        "exam_id": sub.get("exam_id", ""),
        "is_online_exam": sub.get("is_online_exam", False),
        "started_at": sub.get("started_at", ""),
        "submitted_at": sub.get("submitted_at", ""),
        "duration_seconds": sub.get("duration_seconds", 0),
        "screen_switch_count": sub.get("screen_switch_count", 0),
        "switch_violations": sub.get("switch_violations", []),
        "part1_answers": sub.get("answers", {}).get("part1", {}),
        "part2_answers": sub.get("answers", {}).get("part2", {}),
        "part3_answers": sub.get("answers", {}).get("part3", {}),
        "part4_question_id": sub.get("part4_question_id") or sub.get("answers", {}).get("part4_question_id"),
        "part4_answer": sub.get("part4_answer") or sub.get("answers", {}).get("part4_answer", ""),
    }
    result_data = {
        "scores": new_scores,
        "student_stt": sub.get("student_stt", ""),
        "is_online_exam": sub.get("is_online_exam", False),
        "part1_result": p1_res,
        "part2_result": p2_res,
        "part3_result": p3_res,
        "part4_result": part4_res,
        "screen_switch_count": sub.get("screen_switch_count", 0),
        "switch_violations": sub.get("switch_violations", []),
        "submitted_at": sub.get("submitted_at", ""),
        "duration_seconds": sub.get("duration_seconds", 0),
    }

    save_submission(submission_data, result_data)
    invalidate_submissions_cache()

    return {
        "success": True,
        "message": f"Đã lưu điểm tự luận ({req.part4_score:.2f} đ) và cập nhật tổng điểm ({new_scores['total_score']:.2f} đ) thành công!",
        "new_scores": new_scores,
        "part4_result": part4_res
    }


@router.post("/submissions/essay/regrade/{submission_id}")
async def regrade_essay_submission(submission_id: str, request: Request):
    """Yêu cầu AI chấm lại bài tự luận cho một thí sinh cụ thể."""
    from ..routers.exam_builder import _list_exam_files
    from ..services.grading_service import calculate_total_score
    from ..services.ai_service import grade_essay
    from ..database import save_submission, invalidate_submissions_cache

    current_user = get_current_user_from_request(request)
    sub = get_submission(submission_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài thi!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        my_exam_ids = {e['id'] for e in _list_exam_files(current_user)}
        if sub.get('exam_id') not in my_exam_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền chấm bài thi của giáo viên khác!")

    part4_ans = sub.get("part4_answer") or sub.get("answers", {}).get("part4_answer", "")
    if not part4_ans.strip():
        raise HTTPException(status_code=400, detail="Học sinh không làm bài tự luận (để trống), không thể chấm AI!")

    exam = load_exam(sub.get("exam_id"))
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi!")

    p4_questions = exam.get("parts", {}).get("part4", {}).get("questions", [])
    p4_qid = sub.get("part4_question_id") or sub.get("answers", {}).get("part4_question_id")
    question = next((q for q in p4_questions if q.get("id") == p4_qid), None) if p4_qid else None
    if not question and p4_questions:
        question = p4_questions[0]

    rubric = question.get("rubric", {}) if question else {}
    sample_answer = (
        rubric.get("sample_answer")
        or (question.get("guide") if question else "")
        or (question.get("solution") if question else "")
        or (question.get("answer") if question else "")
        or ""
    )

    q_points = question.get("points") if question else None
    if q_points is not None:
        try:
            rubric["max_score"] = float(q_points)
        except Exception:
            pass
    elif not rubric.get("max_score"):
        rubric["max_score"] = float(exam.get("scoring", {}).get("part4_total", 1.0))

    ai_result = await grade_essay(
        question_text=question.get("text", "") if question else "Câu hỏi tự luận",
        student_answer=part4_ans,
        rubric=rubric,
        sample_answer=sample_answer,
        subject=exam.get("subject", "Toán học"),
        grade=str(exam.get("grade", ""))
    )

    p4_score = ai_result.get("score", 0.0)
    ai_result["status"] = "graded"

    p1_res = sub.get("part1_result") or {"score": 0.0, "max_score": 0.0}
    p2_res = sub.get("part2_result") or {"score": 0.0, "max_score": 0.0}
    p3_res = sub.get("part3_result") or {"score": 0.0, "max_score": 0.0}

    new_scores = calculate_total_score(p1_res, p2_res, p3_res, p4_score, exam)

    submission_data = {
        "submission_id": sub["submission_id"],
        "student_name": sub.get("student_name", ""),
        "student_class": sub.get("student_class", ""),
        "student_stt": sub.get("student_stt", ""),
        "exam_id": sub.get("exam_id", ""),
        "is_online_exam": sub.get("is_online_exam", False),
        "started_at": sub.get("started_at", ""),
        "submitted_at": sub.get("submitted_at", ""),
        "duration_seconds": sub.get("duration_seconds", 0),
        "screen_switch_count": sub.get("screen_switch_count", 0),
        "switch_violations": sub.get("switch_violations", []),
        "part1_answers": sub.get("answers", {}).get("part1", {}),
        "part2_answers": sub.get("answers", {}).get("part2", {}),
        "part3_answers": sub.get("answers", {}).get("part3", {}),
        "part4_question_id": p4_qid,
        "part4_answer": part4_ans,
    }
    result_data = {
        "scores": new_scores,
        "student_stt": sub.get("student_stt", ""),
        "is_online_exam": sub.get("is_online_exam", False),
        "part1_result": p1_res,
        "part2_result": p2_res,
        "part3_result": p3_res,
        "part4_result": ai_result,
        "screen_switch_count": sub.get("screen_switch_count", 0),
        "switch_violations": sub.get("switch_violations", []),
        "submitted_at": sub.get("submitted_at", ""),
        "duration_seconds": sub.get("duration_seconds", 0),
    }

    save_submission(submission_data, result_data)
    invalidate_submissions_cache()

    return {
        "success": True,
        "message": f"AI đã chấm xong! Điểm tự luận: {p4_score:.2f} đ, Tổng điểm mới: {new_scores['total_score']:.2f} đ",
        "new_scores": new_scores,
        "ai_result": ai_result
    }


@router.get("/stats")
async def get_stats(request: Request, exam_id: str = None, student_class: str = None, subject: str = None, date: str = None, teacher: str = None):
    """Thống kê nhanh cho dashboard — admin thấy tất cả, giáo viên chỉ thấy đề của môn mình. Hỗ trợ lọc theo môn, đề thi, lớp, ngày nộp và giáo viên tạo."""
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    clean_eid = exam_id.strip() if exam_id and exam_id.strip() and exam_id.strip() != "all" else None
    clean_cls = student_class.strip().upper() if student_class and student_class.strip() and student_class.strip() != "all" else None
    clean_sub = subject.strip().lower() if subject and subject.strip() and subject.strip() != "all" else None
    clean_date = date.strip() if date and date.strip() and date.strip() != "all" else None
    clean_teacher = teacher.strip().lower() if teacher and teacher.strip() and teacher.strip() != "all" else None

    submissions = get_all_submissions(exam_id=clean_eid, student_class=clean_cls, submission_date=clean_date)
    all_exams = _list_exam_files()

    # PHÂN QUYỀN CHẶT CHẼ:
    # Super Admin: Thống kê toàn trường. Giáo viên (kể cả cùng môn): CHỈ thống kê đề do chính mình tạo.
    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        user_username = (current_user.get('username') or '').strip().lower()
        accessible_ids = {
            e['id'] for e in all_exams 
            if (e.get('created_by') or '').strip().lower() == user_username
        }
        submissions = [
            s for s in submissions 
            if s.get('exam_id') in accessible_ids
            or (s.get('exam_created_by') or '').strip().lower() == user_username
        ]

    # Lọc theo môn học nếu có tham số subject
    if clean_sub:
        subject_exam_ids = {e['id'] for e in all_exams if (e.get('subject') or '').strip().lower() == clean_sub}
        submissions = [s for s in submissions if s.get('exam_id') in subject_exam_ids or (s.get('subject') or '').strip().lower() == clean_sub]

    # Lọc theo giáo viên tạo đề thi nếu có
    if clean_teacher:
        teacher_exam_ids = {e['id'] for e in all_exams if (e.get('created_by') or '').strip().lower() == clean_teacher}
        submissions = [s for s in submissions if s.get('exam_id') in teacher_exam_ids or (s.get('exam_created_by') or '').strip().lower() == clean_teacher]

    if not submissions:
        return {
            "total_submissions": 0,
            "graded": 0,
            "average_score": 0,
            "max_score": 0,
            "min_score": 0,
            "rank_distribution": {},
            "exam_id": clean_eid,
            "student_class": clean_cls,
            "subject": clean_sub
        }

    graded = [s for s in submissions if s.get("scores")]
    scores = [s["scores"].get("total_score", 0) for s in graded if s.get("scores") and "total_score" in s["scores"]]
    ranks = [s["scores"].get("rank", "Chưa xếp loại") for s in graded if s.get("scores")]

    rank_dist = {}
    for r in ranks:
        rank_dist[r] = rank_dist.get(r, 0) + 1

    return {
        "total_submissions": len(submissions),
        "graded": len(graded),
        "average_score": round(sum(scores) / len(scores), 2) if scores else 0,
        "max_score": max(scores) if scores else 0,
        "min_score": min(scores) if scores else 0,
        "rank_distribution": rank_dist,
        "exam_id": clean_eid,
        "student_class": clean_cls
    }


# ===================== SAO LƯU & PHỤC HỒI CSDL TOÀN DIỆN =====================

@router.get("/backup/download")
async def download_full_backup(request: Request, gz: bool = False):
    """
    Tải file sao lưu CSDL:
    - Super Admin: Tải toàn bộ hệ thống (Đề thi + Bài thi + Tài khoản).
    - Giáo viên bộ môn (kể cả role='admin' nếu không phải super admin): CHỈ tải đề thi và bài thi do chính mình tạo.
    - gz=True: Nén GZip trực tiếp (.json.gz) siêu tốc (~3MB), tải trong 1 giây không lo đứt mạng!
    """
    import gzip
    current_user = get_current_user_from_request(request)
    if not current_user:
        raise HTTPException(401, "Yêu cầu đăng nhập tài khoản Quản trị / Giáo viên!")

    is_super_admin = bool(
        current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'
    )
    teacher_owner = None if is_super_admin else current_user.get('username')

    backup_data = export_full_backup(owner=teacher_owner)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if teacher_owner:
        import re as _re
        owner_slug = _re.sub(r'[^a-zA-Z0-9_]', '_', teacher_owner).strip('_')
        base_name = f"sao_luu_gv_{owner_slug}_{timestamp}"
    else:
        base_name = f"sao_luu_toan_bo_he_thong_{timestamp}"

    # Xuất compact json không thụt lề để tốc độ nhanh gấp 5 lần và giảm 50% dung lượng
    content_bytes = json.dumps(backup_data, ensure_ascii=False, separators=(',', ':')).encode("utf-8")

    if gz or request.query_params.get("format") == "gz":
        gz_bytes = gzip.compress(content_bytes, compresslevel=6)
        filename = f"{base_name}.json.gz"
        return Response(
            content=gz_bytes,
            media_type="application/gzip",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                "Content-Length": str(len(gz_bytes))
            }
        )

    filename = f"{base_name}.json"
    return Response(
        content=content_bytes,
        media_type="application/json",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Content-Length": str(len(content_bytes))
        }
    )


@router.post("/backup/restore")
async def restore_full_backup(request: Request, file: UploadFile = File(...)):
    """
    Khôi phục CSDL từ file JSON (.json) hoặc file nén GZip (.json.gz):
    - Super Admin: Phục hồi toàn bộ hệ thống (Đề thi + Bài thi + Tài khoản + Cấu hình).
    - Giáo viên bộ môn (kể cả role='admin' nếu không phải super admin): CHỈ phục hồi các đề thi và bài thi do chính mình tạo.
      Tuyệt đối KHÔNG ghi đè giáo viên khác và KHÔNG được phục hồi tài khoản/cấu hình chung.
    """
    current_user = get_current_user_from_request(request)
    if not current_user:
        raise HTTPException(401, "Yêu cầu đăng nhập tài khoản Quản trị / Giáo viên!")

    is_super_admin = bool(
        current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin'
    )
    teacher_owner = None if is_super_admin else current_user.get('username')

    try:
        content = await file.read()
        # Tự động giải nén nếu file tải lên là gzip (.gz)
        if content.startswith(b'\x1f\x8b'):
            import gzip
            content = gzip.decompress(content)

        backup_data = json.loads(content.decode("utf-8"))
        if backup_data.get("type") == "users_backup" or ("users" in backup_data and "exams" not in backup_data and "submissions" not in backup_data):
            if not is_super_admin:
                raise HTTPException(403, "Chỉ Quản trị viên (Super Admin) mới có quyền khôi phục tài khoản!")
            res_u = import_users_backup(backup_data)
            invalidate_auth_cache()
            return {
                "success": True,
                "message": f"Khôi phục tài khoản thành công: Thêm mới {res_u['restored']} tài khoản, cập nhật {res_u['updated']} tài khoản!",
                "details": res_u
            }

        res = import_full_backup(backup_data, allowed_owner=teacher_owner)
        invalidate_auth_cache()
        if teacher_owner:
            msg = f"Khôi phục CSDL thành công: Đã phục hồi {res['restored_exams']} đề thi, {res['restored_submissions']} bài thi của học sinh thuộc tài khoản {teacher_owner}! (Không ảnh hưởng đến giáo viên khác)"
        else:
            msg = f"Khôi phục toàn bộ CSDL thành công! Đã phục hồi {res['restored_exams']} đề thi, {res['restored_submissions']} bài làm học sinh, {res.get('restored_users', 0)} tài khoản."

        return {
            "success": True,
            "message": msg,
            "details": res
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lỗi khôi phục sao lưu: {e}")
        raise HTTPException(400, f"File sao lưu không hợp lệ hoặc bị lỗi: {str(e)}")


# ===================== CÁC ENDPOINT IN ẤN (GIÁO VIÊN & ADMIN) =====================

@router.get("/print/submission/{submission_id}", response_class=HTMLResponse)
async def print_student_submission(submission_id: str, request: Request):
    """
    In toàn bộ bài thi của học sinh:
    Bao gồm thông tin học sinh, câu hỏi, lựa chọn của học sinh, đáp án đúng của đề, ký hiệu Đúng/Sai, điểm số từng phần và nhận xét.
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    sub = get_submission(submission_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài nộp của học sinh!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        accessible_ids = {e['id'] for e in _list_exam_files(current_user)}
        if sub.get("exam_id") not in accessible_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem/in bài thi của giáo viên khác!")

    raw_exam = sub.get("exam_data") or load_exam(sub.get("exam_id", "exam_001"))
    if not raw_exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi tương ứng!")

    from ..services.bank_service import resolve_student_exam
    exam = resolve_student_exam(sub, raw_exam)

    html = export_student_exam_print_html(sub, exam)
    return HTMLResponse(content=html)


@router.get("/print/exam/{exam_id}", response_class=HTMLResponse)
async def print_clean_exam(exam_id: str, request: Request):
    """
    In đề thi giấy cho học sinh:
    Bao gồm tiêu đề, khung điền thông tin học sinh/SBD, nội dung đề bài (KHÔNG CÓ ĐÁP ÁN ĐỎ) để photocopy/phát cho học sinh.
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        accessible_ids = {e['id'] for e in _list_exam_files(current_user)}
        if exam_id not in accessible_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem/in đề thi của giáo viên khác!")

    html = export_clean_exam_print_html(exam)
    return HTMLResponse(content=html)


@router.get("/print/answers/{exam_id}", response_class=HTMLResponse)
async def print_exam_answers(exam_id: str, request: Request):
    """
    In ma trận đáp án gốc và hướng dẫn chấm bài thi:
    Bao gồm bảng ma trận đáp án Phần I, Phần II, Phần III và toàn bộ đề thi có đánh dấu đỏ đáp án chuẩn.
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    exam = load_exam(exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi!")

    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        accessible_ids = {e['id'] for e in _list_exam_files(current_user)}
        if exam_id not in accessible_ids:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem/in đáp án đề thi của giáo viên khác!")

    html = export_exam_answers_print_html(exam)
    return HTMLResponse(content=html)


@router.get("/export/docx/{exam_id}")
async def admin_export_exam_docx(exam_id: str, request: Request):
    """Xuất đề thi ra file Word (.docx) chuẩn Bộ GD&ĐT 2026 (Chỉ Super Admin)."""
    from .exam_builder import export_exam_docx
    return await export_exam_docx(exam_id, request)


@router.get("/print/submissions/class", response_class=HTMLResponse)
async def print_class_submissions(
    request: Request,
    student_class: Optional[str] = Query(None),
    exam_id: Optional[str] = Query(None),
    subject: Optional[str] = Query(None),
    date: Optional[str] = Query(None),
    teacher: Optional[str] = Query(None),
    ids: Optional[str] = Query(None),
    batch: Optional[int] = Query(None),
    batch_size: Optional[int] = Query(40),
    all_pages: Optional[bool] = Query(False)
):
    """
    In toàn bộ bài thi đã nộp của học sinh theo Lớp / Đề thi / Bộ lọc / Danh sách đã chọn:
    Tối ưu siêu tốc cho khối lượng lớn (500+ trang), hỗ trợ in theo đợt 30-50 bài hoặc in toàn bộ.
    """
    from ..routers.exam_builder import _list_exam_files
    current_user = get_current_user_from_request(request)
    clean_eid = exam_id.strip() if exam_id and exam_id.strip() and exam_id.strip() != "all" else None
    clean_cls = student_class.strip().upper() if student_class and student_class.strip() and student_class.strip() != "all" else None
    clean_sub = subject.strip().lower() if subject and subject.strip() and subject.strip() != "all" else None
    clean_date = date.strip() if date and date.strip() and date.strip() != "all" else None
    clean_teacher = teacher.strip().lower() if teacher and teacher.strip() and teacher.strip() != "all" else None

    submissions = get_all_submissions(exam_id=clean_eid, student_class=clean_cls, submission_date=clean_date)
    all_exams = _list_exam_files()

    # Nếu có danh sách ID cụ thể (học sinh được chọn bằng checkbox)
    if ids and ids.strip():
        id_set = {i.strip() for i in ids.split(",") if i.strip()}
        submissions = [s for s in submissions if (s.get("submission_id") in id_set or s.get("id") in id_set)]

    # Lọc theo quyền giáo viên (chỉ Super Admin mặc định mới thấy tất cả môn)
    is_super_admin = bool(
        current_user and (current_user.get('is_protected') or current_user.get('username', '').lower() == 'admin')
    )
    if current_user and not is_super_admin:
        accessible_ids = set()
        for e in _list_exam_files(current_user):
            accessible_ids.add(e.get('id', ''))
            accessible_ids.add(e.get('file', ''))
            accessible_ids.add(e.get('id', '').replace('.json', ''))
            accessible_ids.add(f"{e.get('id', '')}.json")
        submissions = [
            s for s in submissions 
            if s.get('exam_id') in accessible_ids 
            or (s.get('exam_id') or '').replace('.json', '') in accessible_ids
        ]

    # Lọc theo môn học nếu có tham số subject
    if clean_sub:
        subject_exam_ids = set()
        for e in all_exams:
            if (e.get('subject') or '').strip().lower() == clean_sub:
                eid = e.get('id', '')
                subject_exam_ids.add(eid)
                subject_exam_ids.add(eid.replace('.json', ''))
                subject_exam_ids.add(f"{eid}.json")
        submissions = [
            s for s in submissions 
            if s.get('exam_id') in subject_exam_ids 
            or (s.get('exam_id') or '').replace('.json', '') in subject_exam_ids
        ]

    # Lọc theo giáo viên tạo đề thi nếu có
    if clean_teacher:
        teacher_exam_ids = set()
        for e in all_exams:
            if (e.get('created_by') or '').strip().lower() == clean_teacher:
                eid = e.get('id', '')
                teacher_exam_ids.add(eid)
                teacher_exam_ids.add(eid.replace('.json', ''))
                teacher_exam_ids.add(f"{eid}.json")
        submissions = [
            s for s in submissions 
            if s.get('exam_id') in teacher_exam_ids 
            or (s.get('exam_id') or '').replace('.json', '') in teacher_exam_ids
            or (s.get('exam_created_by') or '').strip().lower() == clean_teacher
        ]

    if not submissions:
        return HTMLResponse(
            content="""<!DOCTYPE html><html lang='vi'><head><meta charset='UTF-8'><title>Không có bài nộp</title>
            <script src='https://cdn.tailwindcss.com'></script></head>
            <body class='p-8 text-center bg-gray-50 flex items-center justify-center min-h-screen'>
              <div class='bg-white p-6 rounded-2xl shadow border max-w-md'>
                <p class='text-4xl mb-3'>📋</p>
                <h2 class='font-bold text-lg text-gray-800 mb-2'>Không có bài nộp nào phù hợp!</h2>
                <p class='text-sm text-gray-600 mb-4'>Chưa có học sinh nào nộp bài thuộc lớp hoặc bộ lọc được chọn.</p>
                <button onclick='window.close()' class='px-4 py-2 bg-blue-600 text-white rounded-xl text-sm font-semibold'>Đóng tab</button>
              </div>
            </body></html>""",
            status_code=200
        )

    # 1. Sắp xếp danh sách học sinh theo Lớp và Tên để đồng bộ với bộ chia đợt in
    sorted_subs = sorted(
        submissions,
        key=lambda s: (
            (s.get("student_class") or "").strip().upper(),
            (s.get("student_name") or "").strip().lower()
        )
    )

    # 2. TỐI ƯU SIÊU TỐC: Chỉ nạp chi tiết đúng 40 bài của đợt in hiện tại (thay vì nạp tất cả 1.200 bài)
    b_size = max(10, min(int(batch_size or 40), 200))
    total_subs = len(sorted_subs)
    total_batches = (total_subs + b_size - 1) // b_size if total_subs > 0 else 1
    curr_b = max(1, min(int(batch or 1), total_batches))

    if not all_pages and total_subs > b_size:
        s_idx = (curr_b - 1) * b_size
        e_idx = min(s_idx + b_size, total_subs)
        target_subs = sorted_subs[s_idx:e_idx]
    else:
        target_subs = sorted_subs

    # 3. Nạp đầy đủ thông tin bài nộp cho đúng các bài cần in trong đợt
    full_submissions = []
    for s in target_subs:
        sub_id = s.get("submission_id") or s.get("id")
        full_sub = get_submission(sub_id) if sub_id else None
        if full_sub:
            full_submissions.append(full_sub)
        else:
            full_submissions.append(s)
    submissions = full_submissions

    # 4. Nạp thông tin các đề thi tương ứng (tận dụng In-Memory Exam Cache siêu tốc)
    exams_cache = {}
    for s in submissions:
        eid = s.get("exam_id")
        if eid and eid not in exams_cache:
            clean_eid_cand = eid.replace(".json", "")
            e = load_exam(eid) or load_exam(clean_eid_cand) or load_exam(f"{clean_eid_cand}.json")
            if not e:
                for cand in all_exams:
                    if cand.get("id") in (eid, clean_eid_cand) or cand.get("file") in (eid, clean_eid_cand, f"{clean_eid_cand}.json"):
                        e = load_exam(cand.get("id")) or cand
                        break
            if e:
                exams_cache[eid] = e
                exams_cache[clean_eid_cand] = e
                exams_cache[f"{clean_eid_cand}.json"] = e

    html = export_class_submissions_print_html(
        submissions=submissions,
        exams_cache=exams_cache,
        class_name=clean_cls or "Tất cả các lớp",
        exam_id=clean_eid,
        subject=clean_sub,
        batch=curr_b,
        batch_size=b_size,
        all_pages=all_pages,
        request_query=dict(request.query_params),
        total_count=total_subs,
        curr_batch=curr_b,
        total_batches=total_batches
    )
    return HTMLResponse(content=html)


@router.get("/system/storage-info")
async def get_storage_info_api(request: Request):
    """Kiểm tra dung lượng CSDL ngoài (Neon Cloud) và SQLite dự phòng dành cho Super Admin."""
    current_user = get_current_user_from_request(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Chưa đăng nhập!")
    from ..database import get_database_storage_info
    return get_database_storage_info()


@router.post("/system/clear-storage-alert")
async def clear_storage_alert_api(request: Request):
    """Xóa cảnh báo dung lượng sau khi Super Admin đã xử lý xong."""
    current_user = get_current_user_from_request(request)
    if not current_user or not (current_user.get("is_protected") or current_user.get("username", "").lower() == "admin"):
        raise HTTPException(status_code=403, detail="Chỉ Super Admin mới có quyền thực hiện!")
    from ..database import clear_storage_alert
    clear_storage_alert()
    return {"ok": True, "message": "Đã xóa cảnh báo dung lượng."}

