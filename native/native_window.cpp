#define UNICODE
#define _UNICODE
#define NOMINMAX
#include <windows.h>
#include <windowsx.h>
#include <commctrl.h>
#include <shellapi.h>
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>
#include "mini_json.h"

namespace {
constexpr wchar_t kClassName[] = L"CodexCostMonitorNativeCandidate";
constexpr UINT WM_WORKER_DONE = WM_APP + 10;
constexpr UINT WM_SOURCE_CHANGED = WM_APP + 11;
constexpr int ID_REFRESH = 1001;
constexpr int ID_SETTINGS = 1002;
constexpr int ID_DETAILS = 1003;
constexpr int ID_TIMER_REFRESH = 1;
constexpr int ID_TIMER_DEBOUNCE = 2;
constexpr int ID_TIMER_MAX_LATENCY = 3;
constexpr int ID_TIMER_CLOSE_WORKER = 4;
constexpr UINT kRefreshEveryMs = 300000;
constexpr UINT kDebounceMs = 750;
constexpr UINT kMaxNotifyLatencyMs = 9000;
constexpr UINT kCloseWorkerTimeoutMs = 1600;
constexpr size_t kMaxOutputBytes = 1024 * 1024;

enum class WorkerAction { refresh, save_window_geometry, set_stay_on_top };
struct WorkerReply { WorkerAction action; DWORD exit_code; std::wstring output; };

HWND g_window = nullptr;
HWND g_refresh_button = nullptr;
HWND g_settings_button = nullptr;
HWND g_details_button = nullptr;
bool g_refresh_hover = false;
bool g_settings_hover = false;
bool g_details_hover = false;
HWND g_status_text = nullptr;
HWND g_amount_total_text = nullptr;
HWND g_amount_quota_text = nullptr;
HBRUSH g_background_brush = nullptr;
HANDLE g_watch_stop = nullptr;
std::thread g_watcher;
std::mutex g_worker_handle_mutex;
HANDLE g_active_worker = nullptr;
std::wstring g_app_dir;
std::wstring g_db_path;
std::wstring g_codex_home;
std::wstring g_watch_root;
std::wstring g_candidate_root;
std::wstring g_worker_path;
std::wstring g_python_path;
std::wstring g_launch_error;
bool g_production_default_launch = false;
std::wstring g_status = L"正在读取本机用量索引";
std::wstring g_error;
mini_json::Value g_snapshot;
mini_json::Value g_summary;
bool g_has_snapshot = false;
bool g_busy = false;
bool g_pending_refresh = false;
bool g_pending_geometry = false;
bool g_pending_topmost = false;
bool g_user_changed_topmost = false;
bool g_ui_settings_applied = false;
std::atomic<bool> g_close_requested{false};
std::atomic<bool> g_close_deadline_expired{false};
std::atomic<UINT64> g_close_deadline{0};
bool g_show_details = false;
bool g_stay_on_top = false;
bool g_user_moved_or_resized = false;
bool g_scroll_drag = false;
bool g_ignore_settings_response = false;
int g_scroll_y = 0;
int g_content_height = 0;
int g_details_y = 0;
int g_unavailable_reason_height = 0;
int g_unavailable_model_offset = 0;
int g_details_text_height = 0;
int g_cached_reason_width = -1;
int g_cached_details_width = -1;
int g_cached_reason_height = 0;
int g_cached_details_height = 0;
std::wstring g_cached_reason_text;
std::wstring g_cached_details_text;
int g_thumb_drag_y = 0;
int g_thumb_drag_scroll = 0;
UINT64 g_first_change_tick = 0;
std::atomic<bool> g_worker_running{false};
WorkerAction g_current_action = WorkerAction::refresh;
RECT g_last_window_rect{};

HFONT g_font_ui = nullptr;
HFONT g_font_small = nullptr;
HFONT g_font_body = nullptr;
HFONT g_font_title = nullptr;
HFONT g_font_amount = nullptr;
HFONT g_font_model = nullptr;
HFONT g_font_bold = nullptr;
HFONT g_font_numeric = nullptr;
HFONT g_font_quota = nullptr;
HFONT g_font_token = nullptr;
int g_font_amount_px = 48;

constexpr COLORREF kBackground = RGB(237, 244, 253);
constexpr COLORREF kInk = RGB(20, 40, 74);
constexpr COLORREF kMuted = RGB(82, 105, 133);
constexpr COLORREF kAccent = RGB(23, 105, 210);
constexpr COLORREF kRule = RGB(198, 213, 232);
constexpr COLORREF kTrack = RGB(217, 229, 243);
constexpr COLORREF kWarn = RGB(184, 106, 22);
constexpr COLORREF kErrorColor = RGB(155, 61, 33);
constexpr COLORREF kWhite = RGB(255, 255, 255);

std::wstring quote(const std::wstring& value) {
    std::wstring out = L"\"";
    size_t backslashes = 0;
    for (wchar_t c : value) {
        if (c == L'\\') {
            ++backslashes;
        } else if (c == L'"') {
            out.append(backslashes * 2 + 1, L'\\');
            out += L'"';
            backslashes = 0;
        } else {
            out.append(backslashes, L'\\');
            out += c;
            backslashes = 0;
        }
    }
    out.append(backslashes * 2, L'\\');
    return out + L"\"";
}

bool make_absolute(std::wstring& path) {
    if (path.empty()) return true;
    DWORD needed = GetFullPathNameW(path.c_str(), 0, nullptr, nullptr);
    if (!needed) return false;
    std::wstring absolute(needed, L'\0');
    DWORD written = GetFullPathNameW(path.c_str(), needed, absolute.data(), nullptr);
    if (!written || written >= needed) return false;
    absolute.resize(written);
    path = std::move(absolute);
    return true;
}

bool is_plain_directory(const std::wstring& path) {
    const DWORD attributes = GetFileAttributesW(path.c_str());
    return attributes != INVALID_FILE_ATTRIBUTES &&
        (attributes & FILE_ATTRIBUTE_DIRECTORY) != 0 &&
        (attributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool is_plain_file(const std::wstring& path) {
    const DWORD attributes = GetFileAttributesW(path.c_str());
    return attributes != INVALID_FILE_ATTRIBUTES &&
        (attributes & FILE_ATTRIBUTE_DIRECTORY) == 0 &&
        (attributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool is_plain_file_or_missing(const std::wstring& path) {
    const DWORD attributes = GetFileAttributesW(path.c_str());
    if (attributes != INVALID_FILE_ATTRIBUTES) {
        return (attributes & FILE_ATTRIBUTE_DIRECTORY) == 0 &&
            (attributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
    }
    const DWORD error = GetLastError();
    return error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND;
}

std::wstring utf8_to_wide(const std::string& value) {
    if (value.empty()) return {};
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), (int)value.size(), nullptr, 0);
    if (!count) count = MultiByteToWideChar(CP_ACP, 0, value.data(), (int)value.size(), nullptr, 0);
    std::wstring result(count, L'\0');
    if (count) {
        if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), (int)value.size(), result.data(), count))
            MultiByteToWideChar(CP_ACP, 0, value.data(), (int)value.size(), result.data(), count);
    }
    return result;
}

std::wstring get_string(const mini_json::Value& object, const wchar_t* key, const std::wstring& fallback = L"") {
    return object.get(key).string_or(fallback);
}

bool get_bool(const mini_json::Value& object, const wchar_t* key, bool fallback = false) {
    const auto& value = object.get(key);
    return value.is_null() ? fallback : value.bool_or(fallback);
}

double get_number(const mini_json::Value& object, const wchar_t* key, double fallback = 0) {
    const auto& value = object.get(key);
    return value.is_null() ? fallback : value.number_or(fallback);
}

std::wstring comma_number(double value) {
    std::wstring digits = std::to_wstring((long long)std::llround(value));
    std::wstring grouped; grouped.reserve(digits.size() + digits.size() / 3);
    for (size_t i = 0; i < digits.size(); ++i) {
        if (i && (digits.size() - i) % 3 == 0) grouped.push_back(L',');
        grouped.push_back(digits[i]);
    }
    return grouped;
}

void set_font(HDC dc, HFONT font) { SelectObject(dc, font); }

void draw_text(HDC dc, const std::wstring& text, RECT rect, HFONT font, COLORREF color,
               UINT flags = DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS) {
    if (text.empty()) return;
    SetBkMode(dc, TRANSPARENT);
    SetTextColor(dc, color);
    set_font(dc, font);
    DrawTextW(dc, text.c_str(), (int)text.size(), &rect, flags);
}

int measure_wrapped_text(const std::wstring& text, HFONT font, int width);
std::wstring build_details_text();

int measure_wrapped_text(const std::wstring& text, HFONT font, int width) {
    if (text.empty()) return 0;
    HDC dc = GetDC(g_window);
    if (!dc) return 18;
    const int saved = SaveDC(dc);
    SelectObject(dc, font);
    RECT rect{0, 0, std::max(1, width), 0};
    DrawTextW(dc, text.c_str(), (int)text.size(), &rect,
        DT_CALCRECT | DT_LEFT | DT_TOP | DT_WORDBREAK | DT_NOPREFIX);
    RestoreDC(dc, saved);
    ReleaseDC(g_window, dc);
    return std::max(18, (int)(rect.bottom - rect.top));
}

std::wstring build_details_text() {
    std::wstring details = get_string(g_summary, L"quotaScope", L"基于本机当前 Codex 日志，未按账户 ID 隔离。");
    std::wstring quota_detail = get_string(g_summary, L"currentQuotaDetail");
    if (!quota_detail.empty() && (get_bool(g_summary, L"ready") || quota_detail != get_string(g_summary, L"estimateDetail"))) details += L"\n" + quota_detail;
    details += L"\n每次约＝模型文本美元等价 ÷ 本周期日志记录次数。";
    if (get_number(g_summary, L"imageGenerations", 0) > 0) details += L"\n" + get_string(g_summary, L"imageProxyDetail");
    return details;
}

std::wstring build_unavailable_reason() {
    return get_string(g_summary, L"estimateDetail", get_string(g_summary, L"currentQuotaDetail", L"正在检查本周期数据。"));
}

int cached_wrapped_height(const std::wstring& text, HFONT font, int width,
                          std::wstring& cached_text, int& cached_width, int& cached_height) {
    if (text != cached_text || width != cached_width) {
        cached_text = text;
        cached_width = width;
        cached_height = measure_wrapped_text(text, font, width);
    }
    return cached_height;
}

void fill_rect(HDC dc, RECT rect, COLORREF color) {
    HBRUSH brush = CreateSolidBrush(color);
    FillRect(dc, &rect, brush);
    DeleteObject(brush);
}

void line(HDC dc, int x1, int y1, int x2, int y2, COLORREF color) {
    HPEN pen = CreatePen(PS_SOLID, 1, color);
    auto old = SelectObject(dc, pen);
    MoveToEx(dc, x1, y1, nullptr); LineTo(dc, x2, y2);
    SelectObject(dc, old); DeleteObject(pen);
}

void rounded_rect(HDC dc, RECT rect, COLORREF color, int radius) {
    HBRUSH brush = CreateSolidBrush(color);
    HBRUSH old_brush = (HBRUSH)SelectObject(dc, brush);
    HPEN pen = CreatePen(PS_NULL, 0, color);
    HPEN old_pen = (HPEN)SelectObject(dc, pen);
    RoundRect(dc, rect.left, rect.top, rect.right, rect.bottom, radius, radius);
    SelectObject(dc, old_pen); SelectObject(dc, old_brush);
    DeleteObject(pen); DeleteObject(brush);
}

void update_child_controls(int client_width, int client_height);
void compute_content_height();
void begin_refresh();
void begin_save_window_geometry();
void begin_set_stay_on_top();
void start_source_watch_if_ready();
void stop_watcher();

std::wstring serialize_geometry_args() {
    RECT rect{};
    if (GetWindowRect(g_window, &rect)) g_last_window_rect = rect;
    RECT client{}; GetClientRect(g_window, &client);
    int width = client.right - client.left;
    int height = client.bottom - client.top;
    return L" --x " + std::to_wstring(rect.left) + L" --y " + std::to_wstring(rect.top) +
        L" --width " + std::to_wstring(width) + L" --height " + std::to_wstring(height);
}

void run_worker(WorkerAction action, const std::wstring& extra_args) {
    if (g_close_requested && g_close_deadline_expired) { DestroyWindow(g_window); return; }
    if (g_close_requested && g_window) {
        const UINT64 now = GetTickCount64(), deadline = g_close_deadline.load();
        SetTimer(g_window, ID_TIMER_CLOSE_WORKER, (UINT)std::max<UINT64>(1, deadline > now ? deadline - now : 1), nullptr);
    }
    if (g_worker_running.exchange(true)) {
        if (action == WorkerAction::refresh) g_pending_refresh = true;
        else if (action == WorkerAction::save_window_geometry) g_pending_geometry = true;
        else g_pending_topmost = true;
        return;
    }
    g_busy = action == WorkerAction::refresh;
    g_current_action = action;
    if (g_busy) {
        g_status = L"正在更新…";
        g_error.clear();
        if (g_refresh_button) {
            EnableWindow(g_refresh_button, FALSE);
            if (GetFocus() == g_refresh_button) SetFocus(g_settings_button);
        }
    }
    RECT client{}; GetClientRect(g_window, &client); update_child_controls(client.right, client.bottom);
    InvalidateRect(g_window, nullptr, FALSE);
    std::thread([action, extra_args]() {
        SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
        HANDLE read_pipe = nullptr, write_pipe = nullptr;
        DWORD exit_code = 1;
        std::string output;
        if (CreatePipe(&read_pipe, &write_pipe, &sa, 0)) {
            SetHandleInformation(read_pipe, HANDLE_FLAG_INHERIT, 0);
            const std::wstring helper = g_app_dir + L"\\refresh_worker.py";
            std::wstring cmd;
            std::wstring application;
            if (!g_worker_path.empty()) {
                application = g_worker_path;
                cmd = quote(g_worker_path);
            } else {
                application = g_python_path;
                cmd = quote(g_python_path) + L" " + quote(helper);
            }
            const wchar_t* action_arg = action == WorkerAction::refresh ? L" --action refresh" :
                action == WorkerAction::save_window_geometry ? L" --action save-window-geometry" : L" --action set-stay-on-top";
            cmd += action_arg;
            if (!g_production_default_launch) cmd += L" --candidate-root " + quote(g_candidate_root);
            cmd += L" --db " + quote(g_db_path);
            if (!g_codex_home.empty()) cmd += L" --codex-home " + quote(g_codex_home);
            cmd += extra_args;
            STARTUPINFOW si{}; si.cb = sizeof(si); si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
            si.wShowWindow = SW_HIDE; si.hStdOutput = write_pipe; si.hStdError = write_pipe;
            si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
            PROCESS_INFORMATION pi{};
            std::vector<wchar_t> mutable_cmd(cmd.begin(), cmd.end()); mutable_cmd.push_back(L'\0');
            if (CreateProcessW(application.c_str(), mutable_cmd.data(), nullptr, nullptr, TRUE, CREATE_NO_WINDOW,
                               nullptr, g_candidate_root.c_str(), &si, &pi)) {
                { std::lock_guard<std::mutex> lock(g_worker_handle_mutex); g_active_worker = pi.hProcess; }
                if (g_close_requested && g_close_deadline_expired) TerminateProcess(pi.hProcess, ERROR_CANCELLED);
                CloseHandle(write_pipe); write_pipe = nullptr;
                char buffer[4096]; DWORD read = 0;
                bool overflow = false;
                while (ReadFile(read_pipe, buffer, sizeof(buffer), &read, nullptr) && read) {
                    if (output.size() + read > kMaxOutputBytes) { overflow = true; break; }
                    output.append(buffer, read);
                }
                if (overflow) TerminateProcess(pi.hProcess, ERROR_BUFFER_OVERFLOW);
                WaitForSingleObject(pi.hProcess, INFINITE);
                GetExitCodeProcess(pi.hProcess, &exit_code);
                if (overflow) { exit_code = ERROR_BUFFER_OVERFLOW; output = "worker output exceeded 1 MiB"; }
                { std::lock_guard<std::mutex> lock(g_worker_handle_mutex); g_active_worker = nullptr; }
                CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
            } else {
                exit_code = GetLastError();
                output = "could not start refresh worker";
            }
            if (write_pipe) CloseHandle(write_pipe);
            CloseHandle(read_pipe);
        }
        auto reply = new WorkerReply{action, exit_code, utf8_to_wide(output)};
        if (!PostMessageW(g_window, WM_WORKER_DONE, 0, reinterpret_cast<LPARAM>(reply))) delete reply;
    }).detach();
}

void begin_refresh() { run_worker(WorkerAction::refresh, L""); }

void begin_save_window_geometry() { run_worker(WorkerAction::save_window_geometry, serialize_geometry_args()); }

void begin_set_stay_on_top() { run_worker(WorkerAction::set_stay_on_top, L" --stay-on-top " + std::wstring(g_stay_on_top ? L"1" : L"0")); }

bool should_save_window_geometry() { return g_ui_settings_applied || g_user_moved_or_resized; }

void apply_ui_state(const mini_json::Value& state) {
    if (!g_user_changed_topmost) {
        g_stay_on_top = get_bool(state, L"stay_on_top", g_stay_on_top);
        SetWindowPos(g_window, g_stay_on_top ? HWND_TOPMOST : HWND_NOTOPMOST, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED);
    }
    const auto& geometry = state.get(L"window_geometry");
    const auto& x = geometry.get(L"x"); const auto& y = geometry.get(L"y");
    const auto& w = geometry.get(L"width"); const auto& h = geometry.get(L"height");
    if (x.kind != mini_json::Value::Kind::number || y.kind != mini_json::Value::Kind::number ||
        w.kind != mini_json::Value::Kind::number || h.kind != mini_json::Value::Kind::number || g_user_moved_or_resized)
        return;
    int width = (int)w.number_value; int height = (int)h.number_value;
    if (width < 420 || height < 560) return;
    RECT area{};
    HMONITOR monitor = MonitorFromWindow(g_window, MONITOR_DEFAULTTONEAREST);
    MONITORINFO mi{sizeof(mi)};
    if (GetMonitorInfoW(monitor, &mi)) area = mi.rcWork;
    RECT outer{0, 0, width, height}; AdjustWindowRectEx(&outer, WS_OVERLAPPEDWINDOW, FALSE, 0);
    const int frame_width = outer.right - outer.left - width;
    const int frame_height = outer.bottom - outer.top - height;
    width = std::min(width, (int)(area.right - area.left) - frame_width);
    height = std::min(height, (int)(area.bottom - area.top) - frame_height);
    int left = std::clamp((int)x.number_value, (int)area.left, (int)area.right - width);
    int top = std::clamp((int)y.number_value, (int)area.top, (int)area.bottom - height);
    outer = RECT{0, 0, width, height};
    AdjustWindowRectEx(&outer, WS_OVERLAPPEDWINDOW, FALSE, 0);
    SetWindowPos(g_window, g_stay_on_top ? HWND_TOPMOST : HWND_NOTOPMOST, left, top,
        outer.right - outer.left, outer.bottom - outer.top, SWP_NOACTIVATE | SWP_FRAMECHANGED);
}

void show_refresh_error(const std::wstring& message) {
    g_error = message.empty() ? L"刷新失败：没有收到有效结果" : message.substr(0, 2500);
    g_status = L"刷新失败，保留上次结果";
    RECT client{}; GetClientRect(g_window, &client); update_child_controls(client.right, client.bottom);
    InvalidateRect(g_window, nullptr, FALSE);
}

void apply_snapshot(const std::wstring& output) {
    mini_json::Value root = mini_json::parse(output);
    if (!get_bool(root, L"ok") || get_number(root, L"protocol") != 1) {
        show_refresh_error(output);
        return;
    }
    if (get_string(root.get(L"range"), L"name") != L"week_cycle") {
        show_refresh_error(L"刷新返回了非 week_cycle 范围");
        return;
    }
    const auto& candidate_summary = root.get(L"summary");
    if (candidate_summary.kind != mini_json::Value::Kind::object ||
        candidate_summary.get(L"ready").kind != mini_json::Value::Kind::boolean ||
        candidate_summary.get(L"amount").kind != mini_json::Value::Kind::string ||
        candidate_summary.get(L"currentQuotaAvailable").kind != mini_json::Value::Kind::boolean ||
        candidate_summary.get(L"models").kind != mini_json::Value::Kind::array) {
        show_refresh_error(L"刷新结果缺少必要的用量字段");
        return;
    }
    g_snapshot = std::move(root);
    g_summary = g_snapshot.get(L"summary");
    g_has_snapshot = true;
    g_error.clear();
    g_status = get_string(g_snapshot, L"status", L"更新完成");
    const auto& state = g_snapshot.get(L"ui_state");
    if (!state.is_null() && !g_ui_settings_applied) { apply_ui_state(state); g_ui_settings_applied = true; }
    std::wstring resolved_home = get_string(g_snapshot, L"codex_home");
    if (!resolved_home.empty() && resolved_home != g_watch_root) {
        stop_watcher(); g_watch_root = std::move(resolved_home); start_source_watch_if_ready();
    }
    compute_content_height();
    RECT client{}; GetClientRect(g_window, &client); update_child_controls(client.right, client.bottom);
    InvalidateRect(g_window, nullptr, FALSE);
}

void finish_worker(WorkerReply* reply) {
    std::unique_ptr<WorkerReply> result(reply);
    g_worker_running = false;
    g_busy = false;
    if (g_refresh_button) EnableWindow(g_refresh_button, TRUE);
    if (result->exit_code == 0) {
        if (result->action == WorkerAction::refresh) apply_snapshot(result->output);
    } else {
        g_error = result->output.empty() ? L"进程退出，代码 " + std::to_wstring(result->exit_code) : result->output.substr(0, 2000);
        g_status = result->action == WorkerAction::refresh ? L"刷新失败，保留上次结果" : L"设置保存失败";
        RECT client{}; GetClientRect(g_window, &client); update_child_controls(client.right, client.bottom);
        InvalidateRect(g_window, nullptr, FALSE);
    }
    if (g_close_requested) {
        if (g_close_deadline_expired) { DestroyWindow(g_window); return; }
        if (g_pending_topmost) { g_pending_topmost = false; begin_set_stay_on_top(); }
        else if (g_pending_geometry) { g_pending_geometry = false; begin_save_window_geometry(); }
        else if (result->action == WorkerAction::refresh && should_save_window_geometry()) begin_save_window_geometry();
        else DestroyWindow(g_window);
        return;
    }
    if (g_pending_topmost) { g_pending_topmost = false; begin_set_stay_on_top(); return; }
    if (g_pending_geometry) { g_pending_geometry = false; begin_save_window_geometry(); return; }
    if (g_pending_refresh) {
        g_pending_refresh = false;
        SetTimer(g_window, ID_TIMER_DEBOUNCE, kDebounceMs, nullptr);
        g_first_change_tick = GetTickCount64();
    }
}

void start_watcher() {
    if (g_watch_root.empty() || g_watch_stop) return;
    g_watch_stop = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!g_watch_stop) return;
    const std::wstring home = g_watch_root;
    HANDLE stop = g_watch_stop;
    HWND hwnd = g_window;
    g_watcher = std::thread([home, stop, hwnd]() {
        const std::wstring sessions = home + L"\\sessions";
        const std::wstring archived = home + L"\\archived_sessions";
        HANDLE watches[2]{};
        const DWORD filter = FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_LAST_WRITE | FILE_NOTIFY_CHANGE_SIZE;
        HANDLE fallbacks[2]{};
        auto create_watch = [&](int i, const std::wstring& path) {
            watches[i] = GetFileAttributesW(path.c_str()) != INVALID_FILE_ATTRIBUTES
                ? FindFirstChangeNotificationW(path.c_str(), TRUE, filter) : INVALID_HANDLE_VALUE;
            if (watches[i] == INVALID_HANDLE_VALUE) {
                fallbacks[i] = CreateEventW(nullptr, TRUE, FALSE, nullptr);
                watches[i] = fallbacks[i];
            }
        };
        create_watch(0, sessions); create_watch(1, archived);
        HANDLE handles[3]{watches[0], watches[1], stop};
        for (;;) {
            const DWORD wait_result = WaitForMultipleObjects(3, handles, FALSE, INFINITE);
            if (wait_result == WAIT_FAILED || WaitForSingleObject(stop, 0) == WAIT_OBJECT_0) break;
            bool changed = false;
            for (int i = 0; i < 2; ++i) {
                if (handles[i] != INVALID_HANDLE_VALUE && WaitForSingleObject(handles[i], 0) == WAIT_OBJECT_0) {
                    changed = true;
                    if (!FindNextChangeNotification(handles[i])) {
                        FindCloseChangeNotification(handles[i]);
                        if (fallbacks[i]) { CloseHandle(fallbacks[i]); fallbacks[i] = nullptr; }
                        create_watch(i, i == 0 ? sessions : archived);
                        handles[i] = watches[i];
                    }
                }
            }
            if (changed) PostMessageW(hwnd, WM_SOURCE_CHANGED, 0, 0);
        }
        for (int i = 0; i < 2; ++i) {
            if (fallbacks[i]) CloseHandle(fallbacks[i]);
            else if (handles[i] != INVALID_HANDLE_VALUE) FindCloseChangeNotification(handles[i]);
        }
    });
}

void stop_watcher() {
    if (g_watch_stop) SetEvent(g_watch_stop);
    if (g_watcher.joinable()) g_watcher.join();
    if (g_watch_stop) { CloseHandle(g_watch_stop); g_watch_stop = nullptr; }
}

void apply_topmost(bool enabled) {
    g_stay_on_top = enabled;
    g_user_changed_topmost = true;
    SetWindowPos(g_window, enabled ? HWND_TOPMOST : HWND_NOTOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED);
    if (g_worker_running) g_pending_topmost = true;
    else begin_set_stay_on_top();
}

void source_changed() {
    if (g_close_requested) return;
    if (!g_first_change_tick) {
        g_first_change_tick = GetTickCount64();
        SetTimer(g_window, ID_TIMER_MAX_LATENCY, kMaxNotifyLatencyMs, nullptr);
    }
    SetTimer(g_window, ID_TIMER_DEBOUNCE, kDebounceMs, nullptr);
}

void request_refresh_or_queue() {
    KillTimer(g_window, ID_TIMER_DEBOUNCE);
    KillTimer(g_window, ID_TIMER_MAX_LATENCY);
    g_first_change_tick = 0;
    if (g_busy || g_worker_running) g_pending_refresh = true;
    else begin_refresh();
}

void update_child_controls(int client_width, int client_height) {
    int margin = 14 + std::clamp((client_width - 400) * 3 / 100, 0, 6);
    const int max_scroll = std::max(0, g_content_height - std::max(0, client_height - 84));
    g_scroll_y = std::clamp(g_scroll_y, 0, max_scroll);
    int middle = client_width / 2;
    int amount_px = std::clamp(31 + (client_width - 28 - 400) * 13 / 100, 31, 43);
    if (amount_px != g_font_amount_px) {
        if (g_font_amount) DeleteObject(g_font_amount);
        g_font_amount_px = amount_px;
        g_font_amount = CreateFontW(-amount_px,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
        if (g_amount_total_text) SendMessageW(g_amount_total_text, WM_SETFONT, (WPARAM)g_font_amount, TRUE);
        if (g_amount_quota_text) SendMessageW(g_amount_quota_text, WM_SETFONT, (WPARAM)g_font_amount, TRUE);
    }
    if (g_refresh_button) MoveWindow(g_refresh_button, client_width - 184, 18, 64, 34, TRUE);
    if (g_settings_button) MoveWindow(g_settings_button, client_width - 91, 18, 72, 34, TRUE);
    if (g_status_text) {
        std::wstring value = g_error.empty() ? g_status : g_status + L" · " + g_error;
        SetWindowTextW(g_status_text, value.c_str());
        MoveWindow(g_status_text, margin, 15, std::max(1, client_width - margin * 2 - 194), 40, TRUE);
    }
    if (g_amount_total_text) {
        const std::wstring value = g_has_snapshot && get_bool(g_summary, L"ready") ? get_string(g_summary, L"amount", L"$—") : L"$—";
        SetWindowTextW(g_amount_total_text, value.c_str());
        int top = 116 - g_scroll_y;
        MoveWindow(g_amount_total_text, margin, top, std::max(20, middle - margin - 15), 52, TRUE);
        ShowWindow(g_amount_total_text, top >= 72 && top + 52 <= client_height - 12 ? SW_SHOW : SW_HIDE);
    }
    if (g_amount_quota_text) {
        const std::wstring value = get_bool(g_summary, L"currentQuotaAvailable") ? get_string(g_summary, L"currentQuota", L"—") : L"—";
        SetWindowTextW(g_amount_quota_text, value.c_str());
        int top = 116 - g_scroll_y;
        MoveWindow(g_amount_quota_text, middle + 20, top, std::max(20, client_width - margin - middle - 20), 52, TRUE);
        ShowWindow(g_amount_quota_text, top >= 72 && top + 52 <= client_height - 12 ? SW_SHOW : SW_HIDE);
    }
    if (g_details_button) {
        int top = 72 + g_details_y - g_scroll_y;
        const int button_height = 26;
        bool visible = top >= 72 && top + button_height <= client_height - 12;
        const std::wstring label = g_show_details ? L"收起统计说明 −" : L"统计范围与估算说明 +";
        SetWindowTextW(g_details_button, label.c_str());
        HDC dc = GetDC(g_window);
        SIZE label_size{};
        if (dc) {
            HGDIOBJ old_font = SelectObject(dc, g_font_small);
            GetTextExtentPoint32W(dc, label.c_str(), (int)label.size(), &label_size);
            SelectObject(dc, old_font);
            ReleaseDC(g_window, dc);
        }
        const int button_width = std::min(client_width - 2 * margin, (int)label_size.cx + 6);
        MoveWindow(g_details_button, margin, top, button_width, button_height, TRUE);
        ShowWindow(g_details_button, visible ? SW_SHOW : SW_HIDE);
        if (!visible && GetFocus() == g_details_button) SetFocus(g_refresh_button);
    }
}

int model_rows_height() {
    const auto& models = g_summary.get(L"models").array_value;
    return models.empty() ? 50 : (int)models.size() * 52;
}

void compute_content_height() {
    RECT client{0, 0, 490, 760};
    if (g_window) GetClientRect(g_window, &client);
    const int client_width = (int)client.right;
    const int margin = 14 + std::clamp((client_width - 400) * 3 / 100, 0, 6);
    const int text_width = std::max(80, client_width - 2 * margin);
    g_unavailable_reason_height = 0;
    g_unavailable_model_offset = 0;
    if (!get_bool(g_summary, L"ready", false)) {
        const std::wstring reason = build_unavailable_reason();
        g_unavailable_reason_height = cached_wrapped_height(reason, g_font_small, text_width,
            g_cached_reason_text, g_cached_reason_width, g_cached_reason_height);
        g_unavailable_model_offset = g_unavailable_reason_height + 2;
    }
    g_details_text_height = 0;
    if (g_show_details) {
        const std::wstring details = build_details_text();
        g_details_text_height = cached_wrapped_height(details, g_font_small, std::max(80, text_width - 8),
            g_cached_details_text, g_cached_details_width, g_cached_details_height);
    }
    g_details_y = 381 + g_unavailable_model_offset + model_rows_height();
    g_content_height = g_details_y + (g_show_details ? 28 + g_details_text_height + 12 : 26 + 12);
}

void draw_rounded_progress(HDC dc, int left, int top, int right, int height, double fraction, COLORREF fill) {
    RECT track{left, top, right, top + height};
    rounded_rect(dc, track, kTrack, height);
    if (fraction > 0) {
        int width = (int)((right - left) * std::clamp(fraction, 0.0, 1.0));
        if (width > 0) { RECT bar{left, top, left + width, top + height}; rounded_rect(dc, bar, fill, height); }
    }
}

void draw_models(HDC dc, int client_width, int scroll_y, int body_top, int body_bottom) {
    const int margin = 14 + std::clamp((client_width - 400) * 3 / 100, 0, 6);
    const int table_right = client_width - margin;
    const int total_width = 70;
    const int call_width = 52;
    const int per_width = 72;
    const int total_right = table_right;
    const int total_left = total_right - total_width;
    const int per_right = total_left - 7;
    const int per_left = per_right - per_width;
    const int calls_right = per_left - 7;
    const int calls_left = calls_right - call_width;
    const int name_right = calls_left - 7;
    int y = 72 + 330 + g_unavailable_model_offset - scroll_y;
    draw_text(dc, L"模型用量", RECT{margin, y + 6, name_right, y + 37}, g_font_title, kInk);
    draw_text(dc, L"次数", RECT{calls_left, y + 6, calls_right, y + 36}, g_font_small, kMuted, DT_RIGHT | DT_VCENTER | DT_SINGLELINE);
    draw_text(dc, L"每次约", RECT{per_left, y + 6, per_right, y + 36}, g_font_small, kMuted, DT_RIGHT | DT_VCENTER | DT_SINGLELINE);
    draw_text(dc, L"等价合计", RECT{total_left, y + 6, total_right, y + 36}, g_font_small, kMuted, DT_RIGHT | DT_VCENTER | DT_SINGLELINE);
    line(dc, margin, y + 40, table_right, y + 40, kRule);
    const auto& models = g_summary.get(L"models").array_value;
    if (models.empty()) {
        draw_text(dc, L"本周期尚无模型用量", RECT{margin, y + 48, table_right - 4, y + 88}, g_font_body, kMuted,
            DT_LEFT | DT_VCENTER | DT_SINGLELINE);
        return;
    }
    int row_y = y + 41;
    for (const auto& model : models) {
        std::wstring label = get_string(model, L"displayName", get_string(model, L"name", get_string(model, L"model", L"未识别模型")));
        std::wstring calls;
        const auto& call_value = model.get(L"calls");
        if (call_value.kind == mini_json::Value::Kind::number) calls = comma_number(call_value.number_value);
        else calls = L"—";
        HGDIOBJ old_model_font = SelectObject(dc, g_font_model);
        SIZE label_size{};
        GetTextExtentPoint32W(dc, label.c_str(), (int)label.size(), &label_size);
        SelectObject(dc, old_model_font);
        const int label_top = row_y + (label_size.cx <= name_right - margin ? 17 : 6);
        draw_text(dc, label, RECT{margin, label_top, name_right, row_y + 50}, g_font_model, kInk,
            DT_LEFT | DT_TOP | DT_WORDBREAK | DT_END_ELLIPSIS);
        draw_text(dc, calls, RECT{calls_left, row_y + 3, calls_right, row_y + 49}, g_font_numeric, kMuted,
            DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);
        draw_text(dc, get_string(model, L"usdPerCallText", L"—"), RECT{per_left, row_y + 3, per_right, row_y + 49}, g_font_numeric, kMuted,
            DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);
        draw_text(dc, get_string(model, L"usdText", L"—"), RECT{total_left, row_y + 3, total_right, row_y + 49}, g_font_bold, kInk,
            DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);
        row_y += 52;
        line(dc, margin, row_y - 1, table_right, row_y - 1, kRule);
    }
}

void draw_content(HDC dc, int client_width, int client_height) {
    compute_content_height();
    const int margin = 14 + std::clamp((client_width - 400) * 3 / 100, 0, 6);
    const int middle = client_width / 2;
    const int content_right = client_width - margin;
    const int body_top = 72;
    const int body_bottom = client_height - 12;
    int viewport_height = std::max(0, body_bottom - body_top);
    int max_scroll = std::max(0, g_content_height - viewport_height);
    g_scroll_y = std::clamp(g_scroll_y, 0, max_scroll);
    int saved = SaveDC(dc);
    IntersectClipRect(dc, 0, body_top, client_width, body_bottom);
    int sy = g_scroll_y;
    // Amount cards.
    draw_text(dc, L"本周用量美元等价", RECT{margin, 82 - sy, middle - 15, 110 - sy}, g_font_body, kMuted);
    line(dc, middle, 81 - sy, middle, 178 - sy, kRule);
    draw_text(dc, L"整周额度估算", RECT{middle + 20, 82 - sy, content_right, 110 - sy}, g_font_body, kMuted);
    line(dc, margin, 197 - sy, content_right, 197 - sy, kRule);

    const double cycle_used = get_number(g_summary, L"cycleUsed", 0);
    const bool cycle_available = get_bool(g_summary, L"cycleAvailable");
    const COLORREF quota_color = cycle_used >= 80 ? kWarn : kAccent;
    draw_text(dc, L"通用额度已用", RECT{margin, 210 - sy, margin + 125, 234 - sy}, g_font_small, kMuted);
    std::wstring used_text = L"—";
    if (!g_summary.get(L"cycleUsed").is_null()) used_text = std::to_wstring((int)std::llround(cycle_used)) + L"%";
    draw_text(dc, used_text, RECT{margin, 233 - sy, margin + 125, 268 - sy}, g_font_quota, quota_color);
    double fraction = get_number(g_summary, L"cycleUsedFraction", 0);
    int bar_left = 141 + std::clamp((client_width - 400) * 31 / 100, 0, 62);
    int bar_width = 70 + std::clamp((client_width - 400) * 595 / 1000, 0, 119);
    int bar_right = std::min(client_width - margin - 155, bar_left + bar_width);
    draw_rounded_progress(dc, bar_left, 242 - sy, bar_right, 10, cycle_available ? fraction : 0, quota_color);
    std::wstring reset = cycle_available ? L"重置于 " + get_string(g_summary, L"cycleReset", L"—") : L"等待额度记录";
    draw_text(dc, reset, RECT{bar_right + 28, 229 - sy, content_right, 262 - sy}, g_font_small, kMuted,
        DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);
    line(dc, margin, 295 - sy, content_right, 295 - sy, kRule);

    line(dc, middle, 317 - sy, middle, 369 - sy, kRule);
    draw_text(dc, L"文本 Token", RECT{margin, 312 - sy, middle - 15, 338 - sy}, g_font_small, kMuted);
    draw_text(dc, get_string(g_summary, L"tokensExact", L"—"), RECT{margin, 338 - sy, middle - 15, 371 - sy}, g_font_token, kInk);
    draw_text(dc, L"图片代理", RECT{middle + 20, 312 - sy, content_right, 338 - sy}, g_font_small, kMuted);
    int image_count = (int)get_number(g_summary, L"imageGenerations", 0);
    std::wstring image_text = image_count > 0 ? std::to_wstring(image_count) + L" 次 · " + get_string(g_summary, L"imageUsdRange", L"无法估算") : L"—";
    draw_text(dc, image_text, RECT{middle + 20, 339 - sy, content_right, 371 - sy}, g_font_body, kInk);
    line(dc, margin, 391 - sy, content_right, 391 - sy, kRule);

    if (!get_bool(g_summary, L"ready", false)) {
        const std::wstring reason = build_unavailable_reason();
        const int reason_bottom = 397 + g_unavailable_reason_height;
        RECT r{margin, 397 - sy, content_right, reason_bottom - sy};
        draw_text(dc, reason, r, g_font_small, kWarn, DT_LEFT | DT_TOP | DT_WORDBREAK | DT_END_ELLIPSIS);
        line(dc, margin, reason_bottom + 6 - sy, content_right, reason_bottom + 6 - sy, kRule);
    }
    draw_models(dc, client_width, sy, body_top, body_bottom);

    int details_top = 72 + g_details_y - sy;
    if (g_show_details) {
        const int text_y = details_top + 28;
        RECT dr{margin, text_y, content_right - 8, text_y + g_details_text_height};
        draw_text(dc, build_details_text(), dr, g_font_small, kMuted, DT_LEFT | DT_TOP | DT_WORDBREAK);
    }
    // Incomplete-estimate details are left directly below the quota fields and scroll with the body.
    (void)body_top; (void)body_bottom;
    RestoreDC(dc, saved);

    // Native scrollbar, shown only when there is content below the viewport.
    if (max_scroll > 0) {
        int track_top = body_top + 2, track_bottom = body_bottom - 2;
        int track_h = track_bottom - track_top;
        int thumb_h = std::max(30, track_h * viewport_height / g_content_height);
        int thumb_top = track_top + (track_h - thumb_h) * g_scroll_y / max_scroll;
        RECT thumb{client_width - 7, thumb_top, client_width - 3, thumb_top + thumb_h};
        rounded_rect(dc, thumb, RGB(193, 203, 216), 4);
    }
}

void paint(HWND hwnd) {
    PAINTSTRUCT ps{}; HDC target = BeginPaint(hwnd, &ps);
    RECT client{}; GetClientRect(hwnd, &client);
    HDC dc = CreateCompatibleDC(target);
    HBITMAP bitmap = CreateCompatibleBitmap(target, client.right, client.bottom);
    HBITMAP old_bitmap = (HBITMAP)SelectObject(dc, bitmap);
    fill_rect(dc, client, kBackground);
    draw_content(dc, client.right, client.bottom);
    BitBlt(target, 0, 0, client.right, client.bottom, dc, 0, 0, SRCCOPY);
    SelectObject(dc, old_bitmap); DeleteObject(bitmap); DeleteDC(dc); EndPaint(hwnd, &ps);
}

void set_scroll(HWND hwnd, int value) {
    RECT client{}; GetClientRect(hwnd, &client);
    compute_content_height();
    int viewport = client.bottom - 84;
    int max_scroll = std::max(0, g_content_height - viewport);
    int next = std::clamp(value, 0, max_scroll);
    if (next != g_scroll_y) { g_scroll_y = next; update_child_controls(client.right, client.bottom); InvalidateRect(hwnd, nullptr, FALSE); }
}

void draw_button(const DRAWITEMSTRUCT* dis) {
    HDC dc = dis->hDC; RECT r = dis->rcItem;
    bool down = (dis->itemState & ODS_SELECTED) != 0;
    bool focus = (dis->itemState & ODS_FOCUS) != 0;
    const int control_id = GetDlgCtrlID(dis->hwndItem);
    const bool details = control_id == ID_DETAILS;
    const bool hot = (dis->itemState & ODS_HOTLIGHT) != 0 ||
        (control_id == ID_REFRESH && g_refresh_hover) ||
        (control_id == ID_SETTINGS && g_settings_hover) ||
        (control_id == ID_DETAILS && g_details_hover);
    COLORREF bg = down ? RGB(214, 230, 249) : (hot ? RGB(229, 239, 251) : RGB(235, 244, 253));
    if (details && !down && !hot && !focus) fill_rect(dc, r, kBackground);
    else rounded_rect(dc, r, bg, details ? 7 : 10);
    wchar_t label[128]{}; GetWindowTextW(dis->hwndItem, label, 128);
    RECT tr{r.left, r.top, r.right, r.bottom};
    const UINT alignment = details ? DT_LEFT : DT_CENTER;
    if (details) tr.left += 2;
    draw_text(dc, label, tr, details ? g_font_small : g_font_body,
        (dis->itemState & ODS_DISABLED) ? kMuted : kAccent, alignment | DT_VCENTER | DT_SINGLELINE);
    if (focus) {
        HPEN pen = CreatePen(PS_SOLID, 1, kAccent);
        auto old_pen = SelectObject(dc, pen);
        auto old_brush = SelectObject(dc, GetStockObject(HOLLOW_BRUSH));
        RoundRect(dc, r.left + 2, r.top + 2, r.right - 2, r.bottom - 2, details ? 6 : 8, details ? 6 : 8);
        SelectObject(dc, old_brush); SelectObject(dc, old_pen); DeleteObject(pen);
    }
}

bool* hover_flag_for(HWND button) {
    switch (GetDlgCtrlID(button)) {
    case ID_REFRESH: return &g_refresh_hover;
    case ID_SETTINGS: return &g_settings_hover;
    case ID_DETAILS: return &g_details_hover;
    default: return nullptr;
    }
}

LRESULT CALLBACK button_hover_subclass(HWND button, UINT message, WPARAM wparam, LPARAM lparam,
                                       UINT_PTR subclass_id, DWORD_PTR reference) {
    bool* hover = hover_flag_for(button);
    if (message == WM_MOUSEMOVE && hover && !*hover) {
        *hover = true;
        TRACKMOUSEEVENT tracking{sizeof(tracking), TME_LEAVE, button, 0};
        TrackMouseEvent(&tracking);
        InvalidateRect(button, nullptr, FALSE);
    } else if (message == WM_MOUSELEAVE && hover && *hover) {
        *hover = false;
        InvalidateRect(button, nullptr, FALSE);
    } else if (message == WM_NCDESTROY) {
        RemoveWindowSubclass(button, button_hover_subclass, subclass_id);
    }
    return DefSubclassProc(button, message, wparam, lparam);
}

void show_settings_menu(HWND hwnd) {
    HMENU menu = CreatePopupMenu();
    AppendMenuW(menu, MF_STRING | (g_stay_on_top ? MF_CHECKED : 0), 1, L"窗口置顶");
    RECT r{}; GetWindowRect(g_settings_button, &r);
    UINT chosen = TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY, r.right, r.bottom, 0, hwnd, nullptr);
    DestroyMenu(menu);
    if (chosen == 1) apply_topmost(!g_stay_on_top);
}

void start_source_watch_if_ready() { if (!g_watcher.joinable() && !g_watch_root.empty()) start_watcher(); }

LRESULT CALLBACK window_proc(HWND hwnd, UINT message, WPARAM wparam, LPARAM lparam) {
    switch (message) {
    case WM_CREATE: {
        g_window = hwnd;
        g_status_text = CreateWindowExW(0, L"STATIC", L"正在读取本机用量索引", WS_CHILD | WS_VISIBLE | SS_LEFT | SS_CENTERIMAGE | SS_ENDELLIPSIS,
            0, 0, 10, 10, hwnd, (HMENU)(INT_PTR)1101, GetModuleHandleW(nullptr), nullptr);
        g_amount_total_text = CreateWindowExW(0, L"STATIC", L"$—", WS_CHILD | WS_VISIBLE | SS_LEFT | SS_CENTERIMAGE | SS_ENDELLIPSIS,
            0, 0, 10, 10, hwnd, (HMENU)(INT_PTR)1102, GetModuleHandleW(nullptr), nullptr);
        g_amount_quota_text = CreateWindowExW(0, L"STATIC", L"—", WS_CHILD | WS_VISIBLE | SS_LEFT | SS_CENTERIMAGE | SS_ENDELLIPSIS,
            0, 0, 10, 10, hwnd, (HMENU)(INT_PTR)1103, GetModuleHandleW(nullptr), nullptr);
        g_refresh_button = CreateWindowExW(0, L"BUTTON", L"刷新", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_NOTIFY | BS_OWNERDRAW,
            0, 0, 64, 34, hwnd, (HMENU)(INT_PTR)ID_REFRESH, GetModuleHandleW(nullptr), nullptr);
        g_settings_button = CreateWindowExW(0, L"BUTTON", L"设置", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_NOTIFY | BS_OWNERDRAW,
            0, 0, 72, 34, hwnd, (HMENU)(INT_PTR)ID_SETTINGS, GetModuleHandleW(nullptr), nullptr);
        g_details_button = CreateWindowExW(0, L"BUTTON", L"统计范围与估算说明 +", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_NOTIFY | BS_OWNERDRAW,
            20, 0, 500, 34, hwnd, (HMENU)(INT_PTR)ID_DETAILS, GetModuleHandleW(nullptr), nullptr);
        for (HWND button : {g_refresh_button, g_settings_button, g_details_button})
            SetWindowSubclass(button, button_hover_subclass, 1, 0);
        SendMessageW(g_refresh_button, WM_SETFONT, (WPARAM)g_font_ui, TRUE);
        SendMessageW(g_settings_button, WM_SETFONT, (WPARAM)g_font_ui, TRUE);
        SendMessageW(g_details_button, WM_SETFONT, (WPARAM)g_font_small, TRUE);
        SendMessageW(g_status_text, WM_SETFONT, (WPARAM)g_font_small, TRUE);
        SendMessageW(g_amount_total_text, WM_SETFONT, (WPARAM)g_font_amount, TRUE);
        SendMessageW(g_amount_quota_text, WM_SETFONT, (WPARAM)g_font_amount, TRUE);
        compute_content_height();
        RECT rc{}; GetClientRect(hwnd, &rc); update_child_controls(rc.right, rc.bottom);
        SetTimer(hwnd, ID_TIMER_REFRESH, kRefreshEveryMs, nullptr);
        return 0;
    }
    case WM_SIZE:
        compute_content_height(); update_child_controls(LOWORD(lparam), HIWORD(lparam)); InvalidateRect(hwnd, nullptr, FALSE); return 0;
    case WM_GETMINMAXINFO: {
        auto* info = reinterpret_cast<MINMAXINFO*>(lparam);
        RECT min_rect{0,0,400,500}; AdjustWindowRectEx(&min_rect, WS_OVERLAPPEDWINDOW, FALSE, 0);
        info->ptMinTrackSize.x = min_rect.right - min_rect.left;
        info->ptMinTrackSize.y = min_rect.bottom - min_rect.top;
        return 0;
    }
    case WM_ENTERSIZEMOVE: g_user_moved_or_resized = true; return 0;
    case WM_EXITSIZEMOVE: {
        RECT r{}; if (GetWindowRect(hwnd, &r)) g_last_window_rect = r;
        return 0;
    }
    case WM_COMMAND:
        if (LOWORD(wparam) == ID_REFRESH && HIWORD(wparam) == BN_CLICKED) { begin_refresh(); return 0; }
        if (LOWORD(wparam) == ID_SETTINGS && HIWORD(wparam) == BN_CLICKED) { show_settings_menu(hwnd); return 0; }
        if (LOWORD(wparam) == ID_DETAILS && HIWORD(wparam) == BN_CLICKED) {
            g_show_details = !g_show_details; RECT rc{}; GetClientRect(hwnd,&rc); compute_content_height(); update_child_controls(rc.right,rc.bottom); InvalidateRect(hwnd,nullptr,FALSE); return 0;
        }
        break;
    case WM_DRAWITEM: draw_button(reinterpret_cast<DRAWITEMSTRUCT*>(lparam)); return TRUE;
    case WM_CTLCOLORSTATIC: {
        HDC dc = (HDC)wparam; HWND control = (HWND)lparam;
        SetBkMode(dc, TRANSPARENT);
        COLORREF color = kInk;
        if (GetDlgCtrlID(control) == 1101) color = g_error.empty() ? kMuted : kErrorColor;
        SetTextColor(dc, color);
        return (LRESULT)g_background_brush;
    }
    case WM_MOUSEWHEEL:
        set_scroll(hwnd, g_scroll_y - GET_WHEEL_DELTA_WPARAM(wparam) / WHEEL_DELTA * 60); return 0;
    case WM_LBUTTONDOWN: {
        RECT rc{}; GetClientRect(hwnd,&rc); int x=GET_X_LPARAM(lparam), y=GET_Y_LPARAM(lparam);
        int viewport=(int)rc.bottom-84; int max_scroll=std::max(0,g_content_height-viewport);
        if (x>=rc.right-12 && y>=72 && max_scroll>0) {
            int track_top=74,track_h=std::max(1,(int)rc.bottom-88);int thumb_h=std::max(30,track_h*viewport/g_content_height);
            int thumb_top=track_top+(track_h-thumb_h)*g_scroll_y/max_scroll;
            if(y>=thumb_top && y<=thumb_top+thumb_h){g_scroll_drag=true;g_thumb_drag_y=y;g_thumb_drag_scroll=g_scroll_y;SetCapture(hwnd);}
            else set_scroll(hwnd,g_scroll_y+(y<thumb_top?-viewport:viewport));
            return 0;
        }
        break;
    }
    case WM_MOUSEMOVE:
        if(g_scroll_drag){RECT rc{};GetClientRect(hwnd,&rc);int viewport=(int)rc.bottom-84;int track_h=std::max(1,(int)rc.bottom-88);int thumb_h=std::max(30,track_h*viewport/std::max(1,g_content_height));int max_scroll=std::max(0,g_content_height-viewport);int range=std::max(1,track_h-thumb_h);set_scroll(hwnd,g_thumb_drag_scroll+(GET_Y_LPARAM(lparam)-g_thumb_drag_y)*max_scroll/range);return 0;} break;
    case WM_LBUTTONUP: if(g_scroll_drag){g_scroll_drag=false;ReleaseCapture();return 0;}break;
    case WM_TIMER:
        if(wparam==ID_TIMER_REFRESH){if(g_busy)g_pending_refresh=true;else begin_refresh();return 0;}
        if(wparam==ID_TIMER_DEBOUNCE){request_refresh_or_queue();return 0;}
        if(wparam==ID_TIMER_MAX_LATENCY){request_refresh_or_queue();return 0;}
        if(wparam==ID_TIMER_CLOSE_WORKER){
            KillTimer(hwnd, ID_TIMER_CLOSE_WORKER);
            g_close_deadline_expired = true;
            { std::lock_guard<std::mutex> lock(g_worker_handle_mutex); if (g_active_worker) TerminateProcess(g_active_worker, ERROR_CANCELLED); }
            if (!g_worker_running) DestroyWindow(hwnd);
            return 0;
        }
        break;
    case WM_SOURCE_CHANGED: source_changed(); return 0;
    case WM_WORKER_DONE: finish_worker(reinterpret_cast<WorkerReply*>(lparam)); return 0;
    case WM_ERASEBKGND: return 1;
    case WM_PAINT: paint(hwnd); return 0;
    case WM_CLOSE:
        if (!g_close_requested) {
            g_close_requested = true;
            g_close_deadline = GetTickCount64() + kCloseWorkerTimeoutMs;
            KillTimer(hwnd, ID_TIMER_REFRESH); KillTimer(hwnd, ID_TIMER_DEBOUNCE); KillTimer(hwnd, ID_TIMER_MAX_LATENCY);
            stop_watcher();
            if (g_worker_running) {
                if (should_save_window_geometry()) g_pending_geometry = true;
                SetTimer(hwnd, ID_TIMER_CLOSE_WORKER, kCloseWorkerTimeoutMs, nullptr);
            }
            else if (should_save_window_geometry()) begin_save_window_geometry();
            else DestroyWindow(hwnd);
        }
        return 0;
    case WM_DESTROY:
        stop_watcher(); PostQuitMessage(0); return 0;
    }
    return DefWindowProcW(hwnd, message, wparam, lparam);
}

void create_fonts() {
    g_font_ui = CreateFontW(-16,0,0,0,FW_NORMAL,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Microsoft YaHei UI");
    g_font_small = CreateFontW(-14,0,0,0,FW_NORMAL,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Microsoft YaHei UI");
    g_font_body = CreateFontW(-16,0,0,0,FW_NORMAL,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Microsoft YaHei UI");
    g_font_title = CreateFontW(-20,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Microsoft YaHei UI");
    g_font_amount = CreateFontW(-48,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
    g_font_model = CreateFontW(-17,0,0,0,FW_NORMAL,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Microsoft YaHei UI");
    g_font_bold = CreateFontW(-15,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
    g_font_numeric = CreateFontW(-14,0,0,0,FW_NORMAL,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
    g_font_quota = CreateFontW(-27,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
    g_font_token = CreateFontW(-23,0,0,0,FW_SEMIBOLD,FALSE,FALSE,FALSE,DEFAULT_CHARSET,OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,L"Segoe UI");
}

void delete_fonts() {
    for (HFONT f : {g_font_ui,g_font_small,g_font_body,g_font_title,g_font_amount,g_font_model,g_font_bold,g_font_numeric,g_font_quota,g_font_token}) if (f) DeleteObject(f);
}

bool parse_args() {
    int argc = 0; LPWSTR* argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return false;
    wchar_t executable[MAX_PATH]{};
    GetModuleFileNameW(nullptr, executable, MAX_PATH);
    const std::wstring executable_path(executable);
    const size_t executable_separator = executable_path.find_last_of(L"\\/");
    const std::wstring executable_name = executable_separator == std::wstring::npos
        ? executable_path : executable_path.substr(executable_separator + 1);
    const bool production_executable =
        CompareStringOrdinal(executable_name.c_str(), -1, L"CodexCostMonitor.exe", -1, TRUE) == CSTR_EQUAL;
    const bool no_arguments = argc == 1;
    if (production_executable && !no_arguments) {
        LocalFree(argv);
        g_launch_error = L"正式程序使用固定的数据和刷新助手路径，不接受命令行覆盖。";
        return false;
    }
    for (int i=1;i<argc;++i) {
        std::wstring arg=argv[i];
        if(arg==L"--db" && i+1<argc)g_db_path=argv[++i];
        else if(arg==L"--codex-home" && i+1<argc)g_codex_home=argv[++i];
        else if(arg==L"--candidate-root" && i+1<argc)g_candidate_root=argv[++i];
        else if(arg==L"--worker" && i+1<argc)g_worker_path=argv[++i];
        else if(arg==L"--python" && i+1<argc)g_python_path=argv[++i];
    }
    LocalFree(argv);
    if (no_arguments) {
        if (!production_executable) {
            g_launch_error = L"无参数启动需要位于项目根目录的 CodexCostMonitor.exe；候选程序请使用 --candidate-root、--db 和 --worker。";
            return false;
        }
        g_production_default_launch = true;
        g_candidate_root = g_app_dir;
        g_db_path = g_candidate_root + L"\\data\\monitor.sqlite3";
        g_worker_path = g_candidate_root + L"\\native-runtime\\worker\\refresh_worker.exe";
        if (!make_absolute(g_candidate_root) || !make_absolute(g_db_path) || !make_absolute(g_worker_path)) {
            g_launch_error = L"无法解析生产数据或刷新助手的项目路径。";
            return false;
        }
        const std::wstring data_dir = g_candidate_root + L"\\data";
        if (!is_plain_directory(g_candidate_root)) {
            g_launch_error = L"应用目录不是普通文件夹，无法安全创建本地数据目录。";
            return false;
        }
        if (!CreateDirectoryW(data_dir.c_str(), nullptr) && GetLastError() != ERROR_ALREADY_EXISTS) {
            g_launch_error = L"无法在应用目录中创建 data 文件夹。";
            return false;
        }
        if (!is_plain_directory(data_dir) || !is_plain_file_or_missing(g_db_path)) {
            g_launch_error = L"未找到现有的生产用量数据库：\n" + g_db_path +
                L"\n请检查 data\\monitor.sqlite3 是否为普通文件；首次启动会在此位置创建数据库。";
            return false;
        }
        const std::wstring runtime_dir = g_candidate_root + L"\\native-runtime";
        const std::wstring worker_dir = runtime_dir + L"\\worker";
        if (!is_plain_directory(runtime_dir) || !is_plain_directory(worker_dir) || !is_plain_file(g_worker_path)) {
            g_launch_error = L"未找到生产刷新助手：\n" + g_worker_path +
                L"\n请恢复普通文件 native-runtime\\worker\\refresh_worker.exe 后重试。";
            return false;
        }
        return true;
    }
    if (g_candidate_root.empty()) {
        g_candidate_root=g_app_dir; size_t sep=g_candidate_root.find_last_of(L"\\/");
        if(sep!=std::wstring::npos)g_candidate_root.resize(sep);
    }
    if (!make_absolute(g_candidate_root) || !make_absolute(g_db_path) ||
        !make_absolute(g_codex_home) || !make_absolute(g_worker_path) || !make_absolute(g_python_path)) return false;
    if (g_worker_path.empty() && g_python_path.empty()) return false;
    return !g_db_path.empty() && (!g_worker_path.empty() || !g_python_path.empty());
}
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, PWSTR, int show) {
    SetProcessDPIAware();
    wchar_t exe[MAX_PATH]{}; GetModuleFileNameW(nullptr, exe, MAX_PATH);
    g_app_dir.assign(exe); g_app_dir.resize(g_app_dir.find_last_of(L"\\/"));
    create_fonts();
    if (!parse_args()) {
        const std::wstring message = g_launch_error.empty()
            ? L"候选启动需指定：--candidate-root <root> --db <isolated-db> --worker <worker.exe>。测试时可选 --codex-home <logs>。"
            : g_launch_error;
        MessageBoxW(nullptr, message.c_str(), L"Codex 用量与美元等价", MB_OK | MB_ICONERROR);
        delete_fonts(); return 2;
    }
    INITCOMMONCONTROLSEX controls{sizeof(controls), ICC_STANDARD_CLASSES}; InitCommonControlsEx(&controls);
    g_background_brush = CreateSolidBrush(kBackground);
    WNDCLASSW wc{}; wc.lpfnWndProc=window_proc;wc.hInstance=instance;wc.lpszClassName=kClassName;wc.hCursor=LoadCursor(nullptr,IDC_ARROW);wc.hbrBackground=(HBRUSH)(COLOR_WINDOW+1);
    RegisterClassW(&wc);
    RECT outer{0,0,490,760}; AdjustWindowRectEx(&outer,WS_OVERLAPPEDWINDOW,FALSE,0);
    HWND hwnd=CreateWindowExW(0,kClassName,L"Codex 用量与美元等价",WS_OVERLAPPEDWINDOW,CW_USEDEFAULT,CW_USEDEFAULT,
        outer.right-outer.left,outer.bottom-outer.top,nullptr,nullptr,instance,nullptr);
    if(!hwnd){delete_fonts();return (int)GetLastError();}
    ShowWindow(hwnd,show);UpdateWindow(hwnd);SetFocus(g_refresh_button);
    start_source_watch_if_ready();
    begin_refresh();
    MSG msg{};
    while(GetMessageW(&msg,nullptr,0,0)>0){
        if (msg.message == WM_KEYDOWN) {
            if (msg.wParam == VK_TAB) {
                HWND next = GetNextDlgTabItem(hwnd, GetFocus(), GetKeyState(VK_SHIFT) < 0);
                if (next) SetFocus(next);
                continue;
            }
            RECT client{}; GetClientRect(hwnd, &client);
            const int viewport = std::max(1, (int)client.bottom - 84);
            if (msg.wParam == VK_PRIOR) { set_scroll(hwnd, g_scroll_y - viewport); continue; }
            if (msg.wParam == VK_NEXT) { set_scroll(hwnd, g_scroll_y + viewport); continue; }
            if (msg.wParam == VK_HOME) { set_scroll(hwnd, 0); continue; }
            if (msg.wParam == VK_END) { set_scroll(hwnd, g_content_height - viewport); continue; }
            if (msg.wParam == VK_UP) { set_scroll(hwnd, g_scroll_y - 60); continue; }
            if (msg.wParam == VK_DOWN) { set_scroll(hwnd, g_scroll_y + 60); continue; }
        }
        TranslateMessage(&msg);DispatchMessageW(&msg);
    }
    delete_fonts();
    if (g_background_brush) DeleteObject(g_background_brush);
    return (int)msg.wParam;
}
