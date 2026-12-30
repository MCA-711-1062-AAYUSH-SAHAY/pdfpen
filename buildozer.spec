[app]
title = PDF Pen
package.name = pdfpen
package.domain = org.example
source.dir = .
source.include_exts = py
source.exclude_dirs = tests,venv,.venv,bin
version = 1.0

# pypdfium2 is NOT listed: on the phone Android's own PdfRenderer is used.
requirements = python3,kivy,pyjnius,android,pypdf

orientation = portrait, landscape, landscape-reverse
fullscreen = 0

android.api = 36
android.minapi = 29
android.ndk = 28c
# one 32-bit build: it also runs on 64-bit phones such as the Redmi 12C
android.archs = armeabi-v7a
android.accept_sdk_license = True

p4a.branch = v2026.05.09

[buildozer]
log_level = 2
warn_on_root = 1
