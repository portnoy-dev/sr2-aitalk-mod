/*
 * test_host.c — мини-реплика движка: грузит AITalk.dll и вызывает её экспорты
 * ровно так, как это сделает скрипт игры (cdecl, wide-строки).
 *
 * Собирается как 32-битный exe и пишет отчёт в UTF-8 файл (консоль Windows
 * калечит кириллицу).
 */

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>

typedef int          (__cdecl *ping_fn)(void);
typedef wchar_t*     (__cdecl *ask_fn)(const wchar_t*);

static void to_utf8(const wchar_t* src, char* dst, int cap)
{
    int n = WideCharToMultiByte(CP_UTF8, 0, src, -1, dst, cap - 1, NULL, NULL);
    if (n < 0) n = 0;
    dst[n] = 0;
}

int main(int argc, char** argv)
{
    HMODULE lib;
    ping_fn ping;
    ask_fn ask;
    FILE* out;
    const wchar_t* ctx;
    DWORD t0, t1;
    char buf[8192];
    int first_ok;

    lib = LoadLibraryA("AITalk.dll");
    if (lib == NULL) {
        out = fopen("test_result.txt", "wb");
        fprintf(out, "FAIL: AITalk.dll not loaded, error=%lu\n", GetLastError());
        fclose(out);
        return 1;
    }

    ping = (ping_fn)GetProcAddress(lib, "LLM_Ping");
    ask  = (ask_fn)GetProcAddress(lib, "LLM_Ask");

    out = fopen("test_result.txt", "wb");
    if (out == NULL) return 1;

    if (ping == NULL || ask == NULL) {
        fprintf(out, "FAIL: exports missing (ping=%p ask=%p)\n", (void*)ping, (void*)ask);
        fclose(out);
        return 1;
    }

    fprintf(out, "exports: LLM_Ping=%p LLM_Ask=%p\n", (void*)ping, (void*)ask);
    fprintf(out, "ping: %d\n", ping());

    if (argc > 1) {
        /* контекст передан UTF-8 аргументом — переводим в wide */
        wchar_t wctx[4096];
        MultiByteToWideChar(CP_UTF8, 0, argv[1], -1, wctx, 4096);
        ctx = wctx;
    } else {
        ctx = L"who=Пиратский корвет Чёрная Звезда;type=PirateCorvette;own=7;race=2;"
              L"talk=0;ai=1;star=Радон;money=1500;p_name=Джейк;turn=120;p_money=8000;p_free=40";
    }

    t0 = GetTickCount();
    ask(ctx);
    t1 = GetTickCount();
    fprintf(out, "ask #1: %lu ms\n", (unsigned long)(t1 - t0));

    t0 = GetTickCount();
    { const wchar_t* reply = ask(ctx); first_ok = (reply != NULL && reply[0] != 0); }
    t1 = GetTickCount();
    fprintf(out, "ask #2 (cache): %lu ms\n", (unsigned long)(t1 - t0));

    if (first_ok) {
        to_utf8(ask(ctx), buf, sizeof(buf));
        fprintf(out, "reply: %s\n", buf);
    } else {
        fprintf(out, "reply: <пусто — агент не ответил или не успел>\n");
    }

    fclose(out);
    FreeLibrary(lib);
    return 0;
}
