package main

import "syscall"

func replace(with, descriptor int) error { return syscall.Dup2(with, descriptor) }
