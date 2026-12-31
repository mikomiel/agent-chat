package main

import "syscall"

// replace makes one descriptor a copy of another. arm64 has no dup2.
func replace(with, descriptor int) error { return syscall.Dup3(with, descriptor, 0) }
