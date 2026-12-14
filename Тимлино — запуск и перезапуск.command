#!/bin/zsh -f
# Finder открывает .command с произвольной рабочей папкой.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
umask 077

print "Тимлино · запуск и перезапуск"
if ! cd -- "${0:A:h}/calendar_assistant_stage1"; then
    print -u2 "Помести ярлык рядом с папкой calendar_assistant_stage1."
elif [[ ! -x .venv/bin/python || ! -f scripts/install_macos.py || ! -f .env ]]; then
    print -u2 "Проверь, что в папке бота есть .venv, .env и scripts/install_macos.py."
elif .venv/bin/python -Bu scripts/install_macos.py; then
    exit 0
fi

if [[ -t 0 ]]; then
    read -r "?Нажми Enter, чтобы закрыть окно. "
fi
exit 1
