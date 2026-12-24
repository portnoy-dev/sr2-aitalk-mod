/*
 * AITalk.dll — мост между скриптовым языком Space Rangers HD и локальным ИИ-агентом.
 *
 * ABI движка (декомпиляция aScript.pas / EC_Expression.pas):
 *   - вызов cdecl: аргументы пушатся справа налево, стек чистит вызывающий;
 *   - str  -> PWideChar (UTF-16, NUL-terminated, память движка);
 *   - возврат str -> указатель на wide-строку; движок сразу копирует её в WideString,
 *     поэтому хватает статического буфера, живущего до следующего вызова;
 *   - int/dword/float -> eax.
 *
 * Схема работы:
 *   LLM_Ask(ctx) -> есть в кэше? отдать мгновенно.
 *                -> нет? поставить задачу рабочему потоку и ждать не дольше wait_ms
 *                   (по умолчанию 1200 мс). Не успели — вернуть пустую строку,
 *                   игра покажет штатный текст, а ответ догонит в кэш и будет
 *                   подхвачен при следующей сборке диалога.
 *
 * Протокол с агентом: HTTP POST /talk, тело = UTF-8 контекст "k=v;k=v;...",
 * ответ = UTF-8 реплика (пусто = «ничего не сгенерировано»).
 */

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <string.h>
#include <stdio.h>

#define AGENT_HOST   "127.0.0.1"
#define DEFAULT_PORT 8765
#define DEFAULT_WAIT 1200

#define BODY_MAX   (64 * 1024)
#define REPLY_MAX  (4 * 1024)
#define CTX_MAX    (8 * 1024)

#define CACHE_SLOTS   24
#define CACHE_TTL_MS  180000
#define JOB_SLOTS     6

static int  g_port = DEFAULT_PORT;
static int  g_wait_ms = DEFAULT_WAIT;
static int  g_ready = 0;              /* конфиг + winsock + поток подняты */
static int  g_wsa_ready = 0;

static wchar_t g_reply[REPLY_MAX];
static wchar_t g_chat_reply[REPLY_MAX];
static wchar_t g_action_reply[REPLY_MAX];
/* id последнего выданного скрипту действия (из ответа "TAG|id"), для LLM_Ack. */
static char g_last_action_id[64];
/* Контекст последней встречи — чтобы /chat продолжал ту же беседу. */
static char g_last_ctx[CTX_MAX];
static int  g_last_ctx_len = 0;

/* ------------------------------- кэш ------------------------------- */

typedef struct {
    unsigned int hash;
    DWORD stamp;
    int used;
    wchar_t text[1200];
} cache_entry;

static cache_entry g_cache[CACHE_SLOTS];
static int g_cache_pos = 0;
static CRITICAL_SECTION g_lock;
static int g_lock_ready = 0;
/* Свой замок для HTTP: буфер ответа статический, и рабочий поток с пингом
   не должны писать в него одновременно. Кэш-замок тут не годится — сетевой
   вызов держится секундами, а кэш нужен игровому потоку сразу. */
static CRITICAL_SECTION g_http_lock;       /* канал /talk (рабочий поток) */
static CRITICAL_SECTION g_http_lock_main;  /* канал /chat, /ping, /decide (игровой поток) */
static SOCKET g_sock_talk = INVALID_SOCKET;
static SOCKET g_sock_main = INVALID_SOCKET;
static char g_raw_talk[BODY_MAX + 4096];
static char g_raw_main[BODY_MAX + 4096];
static int g_http_lock_ready = 0;

static void lock_init(void)
{
    if (!g_lock_ready) {
        InitializeCriticalSection(&g_lock);
        g_lock_ready = 1;
    }
    if (!g_http_lock_ready) {
        InitializeCriticalSection(&g_http_lock);
        InitializeCriticalSection(&g_http_lock_main);
        g_http_lock_ready = 1;
    }
}

static unsigned int fnv1a(const char* data, int len)
{
    unsigned int h = 2166136261u;
    int i;
    for (i = 0; i < len; ++i) {
        h ^= (unsigned char)data[i];
        h *= 16777619u;
    }
    return h;
}

/* Копирует найденную реплику в out. Возвращает 1 при попадании. */
static int cache_lookup(unsigned int hash, wchar_t* out, int out_cap)
{
    DWORD now = GetTickCount();
    int i, found = 0;
    if (!g_lock_ready) return 0;
    EnterCriticalSection(&g_lock);
    for (i = 0; i < CACHE_SLOTS; ++i) {
        if (g_cache[i].used && g_cache[i].hash == hash) {
            if ((DWORD)(now - g_cache[i].stamp) < CACHE_TTL_MS) {
                lstrcpynW(out, g_cache[i].text, out_cap);
                found = 1;
            } else {
                g_cache[i].used = 0;
            }
            break;
        }
    }
    LeaveCriticalSection(&g_lock);
    return found;
}

static void cache_store(unsigned int hash, const wchar_t* text)
{
    cache_entry* e;
    if (!g_lock_ready) return;
    EnterCriticalSection(&g_lock);
    e = &g_cache[g_cache_pos];
    g_cache_pos = (g_cache_pos + 1) % CACHE_SLOTS;
    e->hash = hash;
    e->stamp = GetTickCount();
    e->used = 1;
    lstrcpynW(e->text, text, (int)(sizeof(e->text) / sizeof(wchar_t)));
    LeaveCriticalSection(&g_lock);
}

static void pump_messages(void)
{
    MSG msg;
    while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
}


static int ensure_wsa(void)
{
    WSADATA wd;
    if (g_wsa_ready) return 1;
    if (WSAStartup(MAKEWORD(2, 2), &wd) == 0) {
        g_wsa_ready = 1;
        return 1;
    }
    return 0;
}

static int send_all(SOCKET s, const char* buf, int len)
{
    int sent = 0;
    while (sent < len) {
        int n = send(s, buf + sent, len - sent, 0);
        if (n <= 0) return 0;
        sent += n;
    }
    return 1;
}

/* Закрывает сокет канала и сбрасывает его в INVALID_SOCKET. */
static void http_close(SOCKET* ps)
{
    if (ps != NULL && *ps != INVALID_SOCKET) {
        closesocket(*ps);
        *ps = INVALID_SOCKET;
    }
}

/* Регистронезависимый поиск подстроки в буфере. Возвращает индекс или -1. */
static int ci_find(const char* hay, int hay_len, const char* needle)
{
    int nlen = (int)strlen(needle), i;
    for (i = 0; i + nlen <= hay_len; ++i) {
        int j = 0;
        while (j < nlen) {
            char a = hay[i + j];
            char b = needle[j];
            if (a >= 'A' && a <= 'Z') a = (char)(a + 32);
            if (b >= 'A' && b <= 'Z') b = (char)(b + 32);
            if (a != b) break;
            ++j;
        }
        if (j == nlen) return i;
    }
    return -1;
}

static int parse_content_length(const char* hdr, int hdr_len)
{
    int pos = ci_find(hdr, hdr_len, "content-length:");
    int val = 0, any = 0;
    if (pos < 0) return -1;
    pos += 15;
    while (pos < hdr_len && (hdr[pos] == ' ' || hdr[pos] == '\t')) ++pos;
    while (pos < hdr_len && hdr[pos] >= '0' && hdr[pos] <= '9') {
        val = val * 10 + (hdr[pos] - '0');
        any = 1;
        ++pos;
    }
    return any ? val : -1;
}

/* Один persistent-сокет на канал + keep-alive. Возвращает длину тела ответа.
   pump_msgs=1 только для игрового потока: перекачка сообщений окна во время
   ожидания недопустима из рабочего потока (чужая очередь сообщений). */
static int http_post_unlocked(SOCKET* psock, char* raw, int raw_cap, const char* path,
                              const char* body, int body_len, char* out, int out_cap,
                              DWORD timeout_ms, int pump_msgs)
{
    int attempt;
    int timed_out = 0;
    if (timeout_ms == 0) timeout_ms = 15000;
    if (!ensure_wsa()) return 0;

    for (attempt = 0; attempt < 2; ++attempt) {
        SOCKET s = *psock;
        char header[512];
        int header_len;
        int total = 0;
        int headers_done = -1;
        int content_len = -1;
        int done = 0;
        int fail = 0;
        int body_off;
        int recv_timeout;
        int limit = (int)timeout_ms;
        DWORD started;
        char* split;

        if (s == INVALID_SOCKET) {
            struct sockaddr_in addr;
            s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
            if (s == INVALID_SOCKET) return 0;
            memset(&addr, 0, sizeof(addr));
            addr.sin_family = AF_INET;
            addr.sin_port = htons((unsigned short)g_port);
            addr.sin_addr.s_addr = inet_addr(AGENT_HOST);
            if (connect(s, (struct sockaddr*)&addr, sizeof(addr)) != 0) {
                closesocket(s);
                return 0;
            }
            *psock = s;
        }

        recv_timeout = timeout_ms < 200 ? (int)timeout_ms : 200;
        setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char*)&timeout_ms, sizeof(timeout_ms));
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char*)&recv_timeout, sizeof(recv_timeout));

        header_len = sprintf(header,
            "POST %s HTTP/1.1\r\n"
            "Host: " AGENT_HOST ":%d\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "Content-Length: %d\r\n"
            "Connection: keep-alive\r\n"
            "\r\n",
            path, g_port, body_len);

        if (!send_all(s, header, header_len) || !send_all(s, body, body_len)) {
            http_close(psock);
            continue;
        }

        started = GetTickCount();
        for (;;) {
            int n;
            if (total >= raw_cap - 1) {
                http_close(psock);
                return 0;
            }
            n = recv(s, raw + total, raw_cap - 1 - total, 0);
            if (n > 0) {
                total += n;
                raw[total] = 0;
                if (headers_done < 0) {
                    split = strstr(raw, "\r\n\r\n");
                    if (split != NULL) {
                        headers_done = (int)(split - raw);
                        content_len = parse_content_length(raw, headers_done);
                        if (content_len > raw_cap - 1 - (headers_done + 4)) {
                            http_close(psock);
                            return 0;
                        }
                    }
                }
                if (headers_done >= 0 && content_len >= 0 &&
                    total >= headers_done + 4 + content_len) {
                    done = 1;
                    break;
                }
                if (total >= raw_cap - 1) {
                    http_close(psock);
                    return 0;
                }
                continue;
            }
            if (n == 0) {
                if (headers_done >= 0 && content_len < 0) done = 1;
                else fail = 1;
                break;
            }
            if (WSAGetLastError() == WSAETIMEDOUT) {
                if (pump_msgs) pump_messages();
                if ((int)(GetTickCount() - started) >= limit) {
                    timed_out = 1;
                    break;
                }
                continue;
            }
            fail = 1;
            break;
        }

        /* Таймаут — не рвём и не повторяем: ответ мог уже идти, а игра ждёт. */
        if (timed_out) {
            http_close(psock);
            return 0;
        }
        if (fail || !done) {
            http_close(psock);
            continue;
        }
        raw[total] = 0;

        if (strncmp(raw, "HTTP/1.1 200", 12) != 0 && strncmp(raw, "HTTP/1.0 200", 12) != 0) {
            http_close(psock);
            return 0;
        }

        split = strstr(raw, "\r\n\r\n");
        if (split == NULL) {
            http_close(psock);
            return 0;
        }
        body_off = (int)(split - raw) + 4;
        total -= body_off;
        /* HTTP/1.0 без Content-Length: сервер закрыл соединение — сокет не гоним. */
        if (content_len < 0) http_close(psock);
        if (total <= 0) return 0;
        if (total >= out_cap) total = out_cap - 1;

        memcpy(out, raw + body_off, total);
        out[total] = 0;
        while (total > 0 && (out[total - 1] == '\n' || out[total - 1] == '\r' ||
                             out[total - 1] == ' '  || out[total - 1] == '\t')) {
            out[--total] = 0;
        }
        return total;
    }
    return 0;
}

/* Два канала: /talk живёт в рабочем потоке, остальное — в игровом.
   Раздельные сокеты и замки не дают чату ждать, пока рабочий поток
   дожидается ответа на /talk. */
static int http_post(const char* path, const char* body, int body_len, char* out, int out_cap, DWORD timeout_ms)
{
    int result;
    int talk = (strcmp(path, "/talk") == 0);
    lock_init();
    if (talk) {
        EnterCriticalSection(&g_http_lock);
        result = http_post_unlocked(&g_sock_talk, g_raw_talk, (int)sizeof(g_raw_talk),
                                    path, body, body_len, out, out_cap, timeout_ms, 0);
        LeaveCriticalSection(&g_http_lock);
    } else {
        EnterCriticalSection(&g_http_lock_main);
        result = http_post_unlocked(&g_sock_main, g_raw_main, (int)sizeof(g_raw_main),
                                    path, body, body_len, out, out_cap, timeout_ms, 1);
        LeaveCriticalSection(&g_http_lock_main);
    }
    return result;
}

static int utf8_to_wide(const char* src, int src_len, wchar_t* dst, int dst_cap)
{
    int n;
    if (dst_cap <= 1) return 0;
    n = MultiByteToWideChar(CP_UTF8, 0, src, src_len, dst, dst_cap - 1);
    if (n < 0) n = 0;
    if (n > dst_cap - 1) n = dst_cap - 1;
    dst[n] = 0;
    return n;
}

static int wide_to_utf8(const wchar_t* src, char* dst, int dst_cap)
{
    int n;
    if (dst_cap <= 1) return 0;
    n = WideCharToMultiByte(CP_UTF8, 0, src, -1, dst, dst_cap - 1, NULL, NULL);
    if (n < 0) n = 0;
    if (n > 0) {
        n -= 1;                 /* без завершающего нуля */
        if (n > dst_cap - 1) n = dst_cap - 1;
    }
    dst[n] = 0;
    return n;
}

/* --------------------------- рабочий поток ------------------------- */

typedef struct {
    int used;
    unsigned int hash;
    char ctx[CTX_MAX];
    int ctx_len;
    HANDLE done;
} job_t;

static job_t g_jobs[JOB_SLOTS];
static HANDLE g_wake = NULL;
static HANDLE g_worker = NULL;

static DWORD WINAPI worker_main(LPVOID param)
{
    (void)param;
    for (;;) {
        int i, found = -1;
        WaitForSingleObject(g_wake, INFINITE);
        for (;;) {
            job_t* job = NULL;
            char answer[REPLY_MAX];
            int alen;
            wchar_t wide[REPLY_MAX];

            EnterCriticalSection(&g_lock);
            for (i = 0; i < JOB_SLOTS; ++i) {
                if (g_jobs[i].used) { found = i; break; }
            }
            if (found >= 0) job = &g_jobs[found];
            LeaveCriticalSection(&g_lock);

            if (job == NULL) break;

            alen = http_post("/talk", job->ctx, job->ctx_len, answer, sizeof(answer), 15000);
            if (alen > 0) {
                utf8_to_wide(answer, alen, wide, REPLY_MAX);
                if (wide[0] != 0) cache_store(job->hash, wide);
            }

            EnterCriticalSection(&g_lock);
            job->used = 0;
            LeaveCriticalSection(&g_lock);
            SetEvent(job->done);
            found = -1;
        }
    }
    return 0;
}

static void load_config(void)
{
    wchar_t path[MAX_PATH];
    wchar_t dir[MAX_PATH];
    HMODULE self = NULL;
    int v;

    GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                       (LPCWSTR)&load_config, &self);
    if (GetModuleFileNameW(self, dir, MAX_PATH) > 0) {
        wchar_t* slash = wcsrchr(dir, L'\\');
        if (slash != NULL) {
            *slash = 0;
            lstrcpynW(path, dir, MAX_PATH);
            lstrcatW(path, L"\\AITalk.ini");
            v = (int)GetPrivateProfileIntW(L"AITalk", L"port", DEFAULT_PORT, path);
            if (v > 0 && v < 65536) g_port = v;
            v = (int)GetPrivateProfileIntW(L"AITalk", L"wait_ms", DEFAULT_WAIT, path);
            if (v >= 0 && v <= 20000) g_wait_ms = v;
        }
    }
}

static void ensure_ready(void)
{
    int i;
    if (g_ready) return;
    lock_init();
    if (g_lock_ready && !g_ready) {
        g_ready = 1;                  /* защита от повторного входа */
        load_config();
        ensure_wsa();
        for (i = 0; i < JOB_SLOTS; ++i) {
            g_jobs[i].used = 0;
            g_jobs[i].done = CreateEventW(NULL, FALSE, FALSE, NULL);
        }
        g_wake = CreateEventW(NULL, FALSE, FALSE, NULL);
        if (g_wake != NULL)
            g_worker = CreateThread(NULL, 0, worker_main, NULL, 0, NULL);
    }
}

/* Возвращает 1, если задача поставлена (или уже стояла), 0 — если очередь занята. */
static int submit_job(unsigned int hash, const char* ctx, int ctx_len, HANDLE* evt)
{
    int i, free_slot = -1;
    EnterCriticalSection(&g_lock);
    for (i = 0; i < JOB_SLOTS; ++i) {
        if (g_jobs[i].used && g_jobs[i].hash == hash) {
            *evt = g_jobs[i].done;
            LeaveCriticalSection(&g_lock);
            return 1;
        }
        if (!g_jobs[i].used && free_slot < 0) free_slot = i;
    }
    if (free_slot >= 0) {
        job_t* job = &g_jobs[free_slot];
        job->hash = hash;
        if (ctx_len > CTX_MAX - 1) ctx_len = CTX_MAX - 1;
        memcpy(job->ctx, ctx, ctx_len);
        job->ctx[ctx_len] = 0;
        job->ctx_len = ctx_len;
        job->used = 1;
        ResetEvent(job->done);      /* сигнал мог остаться от прошлой задачи */
        *evt = job->done;
    }
    LeaveCriticalSection(&g_lock);

    if (free_slot < 0) return 0;
    SetEvent(g_wake);
    return 1;
}

/* ============================= ввод текста ============================
 * У движка нет функции ввода строки, поэтому окно рисуем сами. Оно живёт на
 * отдельном потоке: игровой поток в этот момент просто ждёт события, иначе
 * GetMessage начал бы раздавать сообщения окну игры прямо из скрипта.
 */

#define INPUT_CLASS L"AITalkChatInput"
#define INPUT_MAX   512

static wchar_t g_input_text[INPUT_MAX];
static wchar_t g_input_prompt[INPUT_MAX];
static HANDLE  g_input_event = NULL;
static HWND    g_input_hwnd = NULL;
static WNDPROC g_edit_oldproc = NULL;
static int     g_input_ok = 0;
static int     g_input_class_ready = 0;
static int     g_input_busy = 0;

static LRESULT CALLBACK input_wndproc(HWND h, UINT msg, WPARAM wp, LPARAM lp)
{
    switch (msg) {
    case WM_CLOSE:
        g_input_ok = 0;
        DestroyWindow(h);
        return 0;
    case WM_DESTROY:
        g_input_hwnd = NULL;
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(h, msg, wp, lp);
}

static LRESULT CALLBACK input_edit_proc(HWND h, UINT msg, WPARAM wp, LPARAM lp)
{
    if (msg == WM_KEYDOWN) {
        if (wp == VK_RETURN) {
            GetWindowTextW(h, g_input_text, INPUT_MAX);
            g_input_ok = 1;
            DestroyWindow(g_input_hwnd);
            return 0;
        }
        if (wp == VK_ESCAPE) {
            g_input_ok = 0;
            DestroyWindow(g_input_hwnd);
            return 0;
        }
    }
    if (msg == WM_CHAR && (wp == L'\r' || wp == L'\n' || wp == 27)) return 0;
    return CallWindowProcW(g_edit_oldproc, h, msg, wp, lp);
}

static DWORD WINAPI input_thread(LPVOID param)
{
    RECT anchor;
    HINSTANCE inst = GetModuleHandleW(NULL);
    HWND owner = (HWND)param;
    HFONT font;
    MSG msg;
    int w = 700, h = 132, x, y;

    if (!g_input_class_ready) {
        WNDCLASSW wc;
        memset(&wc, 0, sizeof(wc));
        wc.lpfnWndProc = input_wndproc;
        wc.hInstance = inst;
        wc.hCursor = LoadCursorW(NULL, (LPCWSTR)IDC_IBEAM);
        wc.hbrBackground = (HBRUSH)GetStockObject(BLACK_BRUSH);
        wc.lpszClassName = INPUT_CLASS;
        RegisterClassW(&wc);
        g_input_class_ready = 1;
    }

    /* окно ставим по центру игрового, а не экрана: в полноэкранном режиме
       координаты экрана и окна могут не совпадать */
    if (owner == NULL || !GetWindowRect(owner, &anchor) ||
        (anchor.right - anchor.left) < 200) {
        anchor.left = 0;
        anchor.top = 0;
        anchor.right = GetSystemMetrics(SM_CXSCREEN);
        anchor.bottom = GetSystemMetrics(SM_CYSCREEN);
    }
    x = anchor.left + ((anchor.right - anchor.left) - w) / 2;
    y = anchor.top + ((anchor.bottom - anchor.top) - h) / 2;

    g_input_hwnd = CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_DLGMODALFRAME,
        INPUT_CLASS, L"AITalk — сказать своё",
        WS_POPUP | WS_BORDER | WS_CAPTION,
        x, y, w, h, NULL, NULL, inst, NULL);

    if (g_input_hwnd == NULL) {
        SetEvent(g_input_event);
        return 0;
    }

    font = CreateFontW(-19, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                       DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                       CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, L"Segoe UI");
    if (font == NULL) font = (HFONT)GetStockObject(DEFAULT_GUI_FONT);

    CreateWindowExW(0, L"STATIC", g_input_prompt, WS_CHILD | WS_VISIBLE,
                    16, 10, w - 32, 24, g_input_hwnd, NULL, inst, NULL);
    {
        HWND label = GetWindow(g_input_hwnd, GW_CHILD);
        if (label != NULL) SendMessageW(label, WM_SETFONT, (WPARAM)font, TRUE);
    }

    g_edit_oldproc = NULL;
    {
        HWND edit = CreateWindowExW(WS_EX_CLIENTEDGE, L"EDIT", L"",
                                    WS_CHILD | WS_VISIBLE | ES_LEFT | ES_AUTOHSCROLL,
                                    16, 40, w - 32, 32, g_input_hwnd, NULL, inst, NULL);
        if (edit != NULL) {
            SendMessageW(edit, WM_SETFONT, (WPARAM)font, TRUE);
            g_edit_oldproc = (WNDPROC)SetWindowLongPtrW(edit, GWLP_WNDPROC,
                                                        (LONG_PTR)input_edit_proc);
            {
                HWND hint = CreateWindowExW(0, L"STATIC",
                                            L"Enter — отправить, Esc — отмена",
                                            WS_CHILD | WS_VISIBLE,
                                            16, 78, w - 32, 22, g_input_hwnd, NULL, inst, NULL);
                if (hint != NULL) SendMessageW(hint, WM_SETFONT, (WPARAM)font, TRUE);
            }
            ShowWindow(g_input_hwnd, SW_SHOW);
            SetForegroundWindow(g_input_hwnd);
            SetActiveWindow(g_input_hwnd);
            SetFocus(edit);
        }
    }

    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    if (font != NULL) DeleteObject(font);
    SetEvent(g_input_event);
    return 0;
}

/* Показывает окно ввода и возвращает текст (пустая строка = отмена). */
static const wchar_t* ask_user(const wchar_t* prompt)
{
    HANDLE thread;
    int i;

    g_input_text[0] = 0;
    g_input_ok = 0;
    if (g_input_busy) return g_input_text;
    if (prompt != NULL) lstrcpynW(g_input_prompt, prompt, INPUT_MAX);
    else g_input_prompt[0] = 0;

    if (g_input_event == NULL) g_input_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (g_input_event == NULL) return g_input_text;
    ResetEvent(g_input_event);

    g_input_busy = 1;
    thread = CreateThread(NULL, 0, input_thread, (LPVOID)GetForegroundWindow(), 0, NULL);
    if (thread == NULL) {
        g_input_busy = 0;
        return g_input_text;
    }
    {
        DWORD started = GetTickCount();
        while (WaitForSingleObject(g_input_event, 50) == WAIT_TIMEOUT) {
            pump_messages();
            if (GetTickCount() - started >= 300000) break;
        }
    }
    CloseHandle(thread);
    g_input_busy = 0;

    if (!g_input_ok) { g_input_text[0] = 0; return g_input_text; }
    for (i = (int)wcslen(g_input_text) - 1; i >= 0; --i) {
        if (g_input_text[i] == L'\r' || g_input_text[i] == L'\n') g_input_text[i] = L' ';
    }
    return g_input_text;
}

/* ============================ экспорт ============================ */

/* int LLM_Ping() — 1, если агент на связи. */
__cdecl __declspec(dllexport) int LLM_Ping(void)
{
    static char raw[512];
    ensure_ready();
    if (!g_wsa_ready) return 0;
    if (http_post("/ping", "ping", 4, raw, sizeof(raw), 5000) > 0) return 1;
    return 0;
}

/*
 * str LLM_Ask(str context)
 * context: "k=v;k=v;..." (UTF-16 из скрипта).
 * Возврат: реплика или пустая строка.
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Ask(const wchar_t* context)
{
    char utf8[CTX_MAX];
    unsigned int hash;
    int len;
    HANDLE evt = NULL;

    g_reply[0] = 0;
    if (context == NULL) return g_reply;

    ensure_ready();
    if (!g_ready) return g_reply;

    len = wide_to_utf8(context, utf8, sizeof(utf8));
    if (len <= 0) return g_reply;

    /* запоминаем контекст встречи: чат потом дописывает реплики в ту же беседу */
    if (len < CTX_MAX) {
        EnterCriticalSection(&g_lock);
        memcpy(g_last_ctx, utf8, len);
        g_last_ctx[len] = 0;
        g_last_ctx_len = len;
        LeaveCriticalSection(&g_lock);
    }

    hash = fnv1a(utf8, len);
    if (cache_lookup(hash, g_reply, REPLY_MAX)) return g_reply;

    if (!submit_job(hash, utf8, len, &evt)) {
        /* очередь занята: играем штатной репликой, это не ошибка */
        return g_reply;
    }

    if (evt != NULL) {
        DWORD started = GetTickCount();
        while (WaitForSingleObject(evt, 50) == WAIT_TIMEOUT) {
            pump_messages();
            if (GetTickCount() - started >= (DWORD)g_wait_ms) break;
        }
    }

    if (!cache_lookup(hash, g_reply, REPLY_MAX))
        g_reply[0] = 0;
    return g_reply;
}

/*
 * str LLM_Input(str prompt)
 * Показывает окно ввода (движок своего не даёт) и возвращает набранный текст.
 * Пустая строка = игрок отменил ввод.
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Input(const wchar_t* prompt)
{
    const wchar_t* typed = ask_user(prompt);
    lstrcpynW(g_reply, typed, REPLY_MAX);
    return g_reply;
}

/*
 * str LLM_Chat(str message)
 * Отправляет реплику игрока агенту и возвращает готовую ленту беседы
 * (реплики игрока и корабля через перевод строки) для DText().
 * Пустая строка = игрок ничего не сказал или агент не ответил.
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Chat(const wchar_t* message)
{
    static char body[BODY_MAX];
    char msg[REPLY_MAX];
    char answer[BODY_MAX / 2];
    int msg_len, body_len, alen;

    g_chat_reply[0] = 0;
    if (message == NULL) return g_chat_reply;

    ensure_ready();
    if (!g_ready) return g_chat_reply;

    msg_len = wide_to_utf8(message, msg, sizeof(msg));
    if (msg_len <= 0) return g_chat_reply;     /* пустой ввод — не дёргаем модель */
    if (g_last_ctx_len <= 0) return g_chat_reply;

    /* Тело: контекст встречи, перевод строки, реплика игрока. Разделитель
       однозначный: в контексте переводов строк не бывает. */
    body_len = 0;
    EnterCriticalSection(&g_lock);
    if (g_last_ctx_len <= 0 || g_last_ctx_len >= (int)sizeof(body) - 2) {
        LeaveCriticalSection(&g_lock);
        return g_chat_reply;
    }
    memcpy(body, g_last_ctx, g_last_ctx_len);
    body_len = g_last_ctx_len;
    LeaveCriticalSection(&g_lock);
    body[body_len++] = '\n';
    if (msg_len > (int)sizeof(body) - body_len - 1)
        msg_len = (int)sizeof(body) - body_len - 1;
    memcpy(body + body_len, msg, msg_len);
    body_len += msg_len;

    alen = http_post("/chat", body, body_len, answer, sizeof(answer), 15000);
    if (alen <= 0) return g_chat_reply;

    utf8_to_wide(answer, alen, g_chat_reply, REPLY_MAX);
    return g_chat_reply;
}

/*
 * str LLM_Decide(str context)
 * Отправляет контекст корабля в /decide и возвращает JSON-решение (или пусто).
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Decide(const wchar_t* context)
{
    static char body[BODY_MAX];
    char answer[BODY_MAX / 2];
    int len, alen;

    g_chat_reply[0] = 0;
    if (context == NULL) return g_chat_reply;

    ensure_ready();
    if (!g_ready) return g_chat_reply;

    len = wide_to_utf8(context, body, sizeof(body));
    if (len <= 0) return g_chat_reply;

    alen = http_post("/decide", body, len, answer, sizeof(answer), 12000);
    if (alen <= 0) return g_chat_reply;

    utf8_to_wide(answer, alen, g_chat_reply, REPLY_MAX);
    return g_chat_reply;
}

/*
 * str LLM_Action(str context)
 * Забирает у агента очередной pending-тег действия для этого NPC:
 * POST /action_next, ответ "TAG|id" или "NONE". Скрипт получает только тег,
 * а id сохраняется в DLL для последующего LLM_Ack.
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Action(const wchar_t* context)
{
    char utf8[CTX_MAX];
    char answer[256];
    int len, alen;
    char* bar;

    g_action_reply[0] = 0;
    g_last_action_id[0] = 0;
    if (context == NULL) return g_action_reply;

    ensure_ready();
    if (!g_ready) return g_action_reply;

    len = wide_to_utf8(context, utf8, sizeof(utf8));
    if (len <= 0) return g_action_reply;

    alen = http_post("/action_next", utf8, len, answer, sizeof(answer), 4000);
    if (alen <= 0) return g_action_reply;
    if (strcmp(answer, "NONE") == 0) {
        utf8_to_wide(answer, alen, g_action_reply, REPLY_MAX);
        return g_action_reply;
    }

    bar = strchr(answer, '|');
    if (bar != NULL) {
        int tag_len = (int)(bar - answer);
        const char* id = bar + 1;
        int id_len = (int)strlen(id);
        if (id_len > 0 && id_len < (int)sizeof(g_last_action_id)) {
            memcpy(g_last_action_id, id, id_len);
            g_last_action_id[id_len] = 0;
        }
        answer[tag_len] = 0;
        alen = tag_len;
    }
    if (alen <= 0) return g_action_reply;
    if (strcmp(answer, "NONE") == 0) {
        g_last_action_id[0] = 0;
        g_action_reply[0] = 0;
        return g_action_reply;
    }
    utf8_to_wide(answer, alen, g_action_reply, REPLY_MAX);
    return g_action_reply;
}

/*
 * str LLM_Ack(str result)
 * Подтверждение исполнения: result = "1:detail" (исполнено) или "0:detail".
 * Отправляет POST /action_ack: id=<последний id>;applied=1|0;detail=<detail>.
 */
__cdecl __declspec(dllexport) wchar_t* LLM_Ack(const wchar_t* result)
{
    char utf8[512];
    char clean[256];
    char body[512];
    char answer[64];
    int len, i, j, applied, alen;

    g_action_reply[0] = 0;
    ensure_ready();
    if (!g_ready) return g_action_reply;
    if (g_last_action_id[0] == 0) return g_action_reply;
    if (result == NULL) {
        applied = 0;
        clean[0] = 0;
    } else {
        len = wide_to_utf8(result, utf8, sizeof(utf8));
        applied = (len > 0 && utf8[0] == '1') ? 1 : 0;
        j = 0;
        if (len > 0 && utf8[0] == '1' && utf8[1] == ':') i = 2;
        else if (len > 0 && utf8[0] == '0' && utf8[1] == ':') i = 2;
        else i = 0;
        for (; i < len && j < (int)sizeof(clean) - 1; ++i) {
            unsigned char c = (unsigned char)utf8[i];
            if (c == ';' || c == '\r' || c == '\n' || c == '=' || c < 0x20) c = ' ';
            clean[j++] = (char)c;
        }
        clean[j] = 0;
    }
    sprintf(body, "id=%s;applied=%d;detail=%s", g_last_action_id, applied, clean);
    alen = http_post("/action_ack", body, (int)strlen(body), answer, sizeof(answer), 4000);
    if (alen <= 0) return g_action_reply;
    utf8_to_wide(answer, alen, g_action_reply, REPLY_MAX);
    return g_action_reply;
}

/* int LLM_NewStamp() — уникальная метка экземпляра скрипта (защита от дублей). */
static unsigned int g_stamp_base = 0;
static unsigned int g_stamp_counter = 0;
__cdecl __declspec(dllexport) int LLM_NewStamp(void)
{
    unsigned int v;
    ensure_ready();
    if (g_stamp_base == 0) g_stamp_base = (unsigned int)GetTickCount();
    g_stamp_counter++;
    /* нечётный множитель даёт биекцию по модулю 2^31: метки не повторяются */
    v = (g_stamp_base + g_stamp_counter * 2654435761u) & 0x7FFFFFFFu;
    if (v == 0) v = 1;
    return (int)v;
}

/* void LLM_Reset() — сбросить кэш. */
__cdecl __declspec(dllexport) void LLM_Reset(void)
{
    int i;
    ensure_ready();
    if (!g_lock_ready) return;
    EnterCriticalSection(&g_lock);
    for (i = 0; i < CACHE_SLOTS; ++i) g_cache[i].used = 0;
    LeaveCriticalSection(&g_lock);
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved)
{
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) DisableThreadLibraryCalls(inst);
    return TRUE;
}
