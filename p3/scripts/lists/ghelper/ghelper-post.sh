#!/usr/bin/env bash

prep_tmp_noram
askpass

download_file https://github.com/utajum/g-helper-linux/releases/download/v1.0.93/90-ghelper.rules 90-ghelper.rules || die "Failed to download g-helper udev rules."
prep_create /etc/udev/rules.d/90-ghelper.rules
copy_ -f 90-ghelper.rules /etc/udev/rules.d/
sudo_ udevadm control --reload-rules && sudo_ udevadm trigger
