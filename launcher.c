#include <unistd.h>
int main(void) {
    char *argv[] = {
        "/Users/ritikshukla/Desktop/claude-dir/wled-screen-sync/.venv/bin/python",
        "/Users/ritikshukla/Desktop/claude-dir/wled-screen-sync/sync.py",
        0
    };
    execv(argv[0], argv);
    return 1;
}
