/*
 * Native FUSE3 Bridge for OneDrive for Linux.
 * Connects libfuse3 to Python SyncEngine callbacks for on-demand hydration,
 * full folder sync, cross-site SharePoint mounts, multiple custom on-demand directory mounts,
 * POSIX rename/atomic-save/autosave support, and Dolphin xattr status queries.
 */

#define FUSE_USE_VERSION 35

#include <fuse3/fuse.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

typedef int (*cb_getattr_t)(const char *path, int *is_dir, int64_t *size, double *mtime);
typedef int (*cb_readdir_t)(const char *path, char *out_buf, int buf_size);
typedef int (*cb_hydrate_t)(const char *path, int create_if_missing, char *local_path_out, int buf_size);
typedef int (*cb_flush_t)(const char *path, const char *local_path);
typedef int (*cb_mkdir_t)(const char *path);
typedef int (*cb_unlink_t)(const char *path);
typedef int (*cb_rmdir_t)(const char *path);
typedef int (*cb_rename_t)(const char *old_path, const char *new_path, unsigned int flags);
typedef int (*cb_utimens_t)(const char *path, double mtime);
typedef int (*cb_getxattr_t)(const char *path, const char *name, char *val_out, int buf_size);

typedef struct {
    cb_getattr_t fn_getattr;
    cb_readdir_t fn_readdir;
    cb_hydrate_t fn_hydrate;
    cb_flush_t fn_flush;
    cb_mkdir_t fn_mkdir;
    cb_unlink_t fn_unlink;
    cb_rmdir_t fn_rmdir;
    cb_rename_t fn_rename;
    cb_utimens_t fn_utimens;
    cb_getxattr_t fn_getxattr;
    char cache_dir[4096];
} od_ctx_t;

static od_ctx_t g_fallback_ctx = {0};

typedef struct {
    int fd;
    int dirty;
    char local_path[4096];
} od_file_handle_t;

static void *od_init(struct fuse_conn_info *conn, struct fuse_config *cfg) {
    (void)conn;
    if (cfg) {
        cfg->use_ino = 0;
        cfg->entry_timeout = 0.5;
        cfg->attr_timeout = 0.5;
        cfg->negative_timeout = 0.0;
    }
    struct fuse_context *fc = fuse_get_context();
    if (fc && fc->private_data) {
        return fc->private_data;
    }
    return &g_fallback_ctx;
}

static inline od_ctx_t *get_ctx(void) {
    struct fuse_context *fc = fuse_get_context();
    if (fc && fc->private_data) {
        return (od_ctx_t *)fc->private_data;
    }
    return &g_fallback_ctx;
}

static int od_getattr(const char *path, struct stat *stbuf, struct fuse_file_info *fi) {
    memset(stbuf, 0, sizeof(struct stat));
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_getattr) return -ENOSYS;

    int is_dir = 0;
    int64_t size = 0;
    double mtime = 0.0;
    int rc = ctx->fn_getattr(path, &is_dir, &size, &mtime);
    if (rc != 0) {
        return rc;
    }

    /* If we have an open file handle, reflect live written size and mtime immediately */
    if (!is_dir && fi && fi->fh) {
        od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
        struct stat local_st;
        if (fh && fh->fd >= 0 && fstat(fh->fd, &local_st) == 0) {
            size = (int64_t)local_st.st_size;
            double local_mt = (double)local_st.st_mtim.tv_sec + (double)local_st.st_mtim.tv_nsec / 1e9;
            if (local_mt > mtime) {
                mtime = local_mt;
            }
        }
    }

    stbuf->st_uid = getuid();
    stbuf->st_gid = getgid();
    stbuf->st_atim.tv_sec = (time_t)mtime;
    stbuf->st_mtim.tv_sec = (time_t)mtime;
    stbuf->st_ctim.tv_sec = (time_t)mtime;
    stbuf->st_blksize = 4096;

    if (is_dir) {
        stbuf->st_mode = S_IFDIR | 0755;
        stbuf->st_nlink = 2;
        stbuf->st_size = 4096;
        stbuf->st_blocks = 8;
    } else {
        stbuf->st_mode = S_IFREG | 0644;
        stbuf->st_nlink = 1;
        stbuf->st_size = (off_t)size;
        stbuf->st_blocks = (blkcnt_t)((stbuf->st_size + 511) / 512);
    }
    return 0;
}

static int od_access(const char *path, int mask) {
    (void)mask;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_getattr) return 0;
    int is_dir = 0;
    int64_t size = 0;
    double mtime = 0.0;
    int rc = ctx->fn_getattr(path, &is_dir, &size, &mtime);
    return rc == 0 ? 0 : rc;
}

static int od_readdir(const char *path, void *buf, fuse_fill_dir_t filler,
                      off_t offset, struct fuse_file_info *fi,
                      enum fuse_readdir_flags flags) {
    (void)offset;
    (void)fi;
    (void)flags;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_readdir) return -ENOSYS;

    filler(buf, ".", NULL, 0, 0);
    filler(buf, "..", NULL, 0, 0);

    int cap = 262144;
    char *names = (char *)calloc(1, cap);
    if (!names) return -ENOMEM;

    int rc = ctx->fn_readdir(path, names, cap);
    if (rc < 0) {
        free(names);
        return rc;
    }

    char *saveptr = NULL;
    char *line = strtok_r(names, "\n", &saveptr);
    while (line != NULL) {
        if (line[0] != '\0') {
            filler(buf, line, NULL, 0, 0);
        }
        line = strtok_r(NULL, "\n", &saveptr);
    }

    free(names);
    return 0;
}

static int od_open(const char *path, struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_hydrate) return -ENOSYS;

    char local_path[4096];
    memset(local_path, 0, sizeof(local_path));
    int rc = ctx->fn_hydrate(path, 0, local_path, sizeof(local_path));
    if (rc != 0) return rc;

    int acc = fi->flags & O_ACCMODE;
    int want_write = (acc != O_RDONLY);
    int open_flags = want_write ? O_RDWR : O_RDONLY;
    int truncated = 0;
    if (want_write && (fi->flags & O_TRUNC)) {
        open_flags |= O_TRUNC;
        truncated = 1;
    }

    int fd = open(local_path, open_flags);
    if (fd < 0 && want_write && errno == EACCES) {
        /* Ensure cached blob is user-writable before retrying */
        chmod(local_path, 0644);
        fd = open(local_path, open_flags);
    }
    if (fd < 0) return -errno;

    od_file_handle_t *fh = (od_file_handle_t *)calloc(1, sizeof(od_file_handle_t));
    if (!fh) {
        close(fd);
        return -ENOMEM;
    }
    fh->fd = fd;
    fh->dirty = truncated ? 1 : 0;
    snprintf(fh->local_path, sizeof(fh->local_path), "%s", local_path);
    fi->fh = (uint64_t)(uintptr_t)fh;
    return 0;
}

static int od_create(const char *path, mode_t mode, struct fuse_file_info *fi) {
    (void)mode;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_hydrate) return -ENOSYS;

    char local_path[4096];
    memset(local_path, 0, sizeof(local_path));
    int rc = ctx->fn_hydrate(path, 1, local_path, sizeof(local_path));
    if (rc != 0) return rc;

    int fd = open(local_path, O_CREAT | O_TRUNC | O_RDWR, 0644);
    if (fd < 0) return -errno;

    od_file_handle_t *fh = (od_file_handle_t *)calloc(1, sizeof(od_file_handle_t));
    if (!fh) {
        close(fd);
        return -ENOMEM;
    }
    fh->fd = fd;
    fh->dirty = 1;
    snprintf(fh->local_path, sizeof(fh->local_path), "%s", local_path);
    fi->fh = (uint64_t)(uintptr_t)fh;
    return 0;
}

static int od_read(const char *path, char *buf, size_t size, off_t offset,
                   struct fuse_file_info *fi) {
    (void)path;
    od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
    if (!fh) return -EBADF;
    ssize_t res = pread(fh->fd, buf, size, offset);
    if (res < 0) return -errno;
    return (int)res;
}

static int od_write(const char *path, const char *buf, size_t size, off_t offset,
                    struct fuse_file_info *fi) {
    (void)path;
    od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
    if (!fh) return -EBADF;
    ssize_t res = pwrite(fh->fd, buf, size, offset);
    if (res < 0) return -errno;
    fh->dirty = 1;
    return (int)res;
}

static int od_truncate(const char *path, off_t size, struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    if (fi && fi->fh) {
        od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
        if (ftruncate(fh->fd, size) < 0) return -errno;
        fh->dirty = 1;
        return 0;
    }
    if (!ctx || !ctx->fn_hydrate) return -ENOSYS;
    char local_path[4096];
    memset(local_path, 0, sizeof(local_path));
    int rc = ctx->fn_hydrate(path, 0, local_path, sizeof(local_path));
    if (rc != 0) return rc;
    if (truncate(local_path, size) < 0) return -errno;
    if (ctx->fn_flush) {
        rc = ctx->fn_flush(path, local_path);
        if (rc != 0) return rc;
    }
    return 0;
}

static int od_fsync(const char *path, int isdatasync, struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
    if (!fh) return 0;
    int rc = isdatasync ? fdatasync(fh->fd) : fsync(fh->fd);
    if (rc < 0) return -errno;
    if (fh->dirty && ctx && ctx->fn_flush) {
        rc = ctx->fn_flush(path, fh->local_path);
        if (rc == 0) {
            fh->dirty = 0;
        }
        return rc;
    }
    return 0;
}

static int od_flush(const char *path, struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
    if (!fh) return 0;
    fsync(fh->fd);
    int rc = 0;
    if (fh->dirty && ctx && ctx->fn_flush) {
        rc = ctx->fn_flush(path, fh->local_path);
        if (rc == 0) {
            fh->dirty = 0;
        }
    }
    return rc;
}

static int od_release(const char *path, struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
    if (!fh) return 0;
    fsync(fh->fd);
    int rc = 0;
    if (fh->dirty && ctx && ctx->fn_flush) {
        rc = ctx->fn_flush(path, fh->local_path);
        fh->dirty = 0;
    }
    close(fh->fd);
    free(fh);
    fi->fh = 0;
    return rc;
}

static int od_mkdir(const char *path, mode_t mode) {
    (void)mode;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_mkdir) return -ENOSYS;
    return ctx->fn_mkdir(path);
}

static int od_unlink(const char *path) {
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_unlink) return -ENOSYS;
    return ctx->fn_unlink(path);
}

static int od_rmdir(const char *path) {
    od_ctx_t *ctx = get_ctx();
    if (!ctx) return -ENOSYS;
    if (ctx->fn_rmdir) return ctx->fn_rmdir(path);
    if (ctx->fn_unlink) return ctx->fn_unlink(path);
    return -ENOSYS;
}

static int od_rename(const char *from, const char *to, unsigned int flags) {
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_rename) return -ENOSYS;
    return ctx->fn_rename(from, to, flags);
}

static int od_chmod(const char *path, mode_t mode, struct fuse_file_info *fi) {
    (void)mode;
    if (fi && fi->fh) return 0;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_getattr) return 0;
    int is_dir = 0;
    int64_t size = 0;
    double mtime = 0.0;
    int rc = ctx->fn_getattr(path, &is_dir, &size, &mtime);
    return rc == 0 ? 0 : rc;
}

static int od_chown(const char *path, uid_t uid, gid_t gid, struct fuse_file_info *fi) {
    (void)uid;
    (void)gid;
    if (fi && fi->fh) return 0;
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_getattr) return 0;
    int is_dir = 0;
    int64_t size = 0;
    double mtime = 0.0;
    int rc = ctx->fn_getattr(path, &is_dir, &size, &mtime);
    return rc == 0 ? 0 : rc;
}

static int od_utimens(const char *path, const struct timespec tv[2], struct fuse_file_info *fi) {
    od_ctx_t *ctx = get_ctx();
    if (fi && fi->fh) {
        od_file_handle_t *fh = (od_file_handle_t *)(uintptr_t)fi->fh;
        if (fh && fh->fd >= 0) {
            futimens(fh->fd, tv);
        }
    }
    if (!ctx || !ctx->fn_utimens) return 0;

    double mtime = 0.0;
    if (!tv) {
        struct timespec now;
        clock_gettime(CLOCK_REALTIME, &now);
        mtime = (double)now.tv_sec + (double)now.tv_nsec / 1e9;
    } else if (tv[1].tv_nsec == UTIME_OMIT) {
        return 0;
    } else if (tv[1].tv_nsec == UTIME_NOW) {
        struct timespec now;
        clock_gettime(CLOCK_REALTIME, &now);
        mtime = (double)now.tv_sec + (double)now.tv_nsec / 1e9;
    } else {
        mtime = (double)tv[1].tv_sec + (double)tv[1].tv_nsec / 1e9;
    }
    return ctx->fn_utimens(path, mtime);
}

static int od_statfs(const char *path, struct statvfs *stbuf) {
    (void)path;
    od_ctx_t *ctx = get_ctx();
    const char *probe = (ctx && ctx->cache_dir[0]) ? ctx->cache_dir : "/";
    if (statvfs(probe, stbuf) != 0) {
        memset(stbuf, 0, sizeof(struct statvfs));
        stbuf->f_bsize = 4096;
        stbuf->f_frsize = 4096;
        stbuf->f_blocks = 268435456ULL;  /* 1 TiB virtual capacity */
        stbuf->f_bfree  = 134217728ULL;
        stbuf->f_bavail = 134217728ULL;
        stbuf->f_files  = 10000000ULL;
        stbuf->f_ffree  = 9000000ULL;
        stbuf->f_favail = 9000000ULL;
    }
    stbuf->f_namemax = 255;
    return 0;
}

static int od_getxattr(const char *path, const char *name, char *value, size_t size) {
    od_ctx_t *ctx = get_ctx();
    if (!ctx || !ctx->fn_getxattr) return -ENODATA;
    char tmp[4096];
    memset(tmp, 0, sizeof(tmp));
    int len = ctx->fn_getxattr(path, name, tmp, sizeof(tmp));
    if (len < 0) return len;
    if (size == 0) return len;
    if ((size_t)len > size) return -ERANGE;
    memcpy(value, tmp, len);
    return len;
}

static int od_setxattr(const char *path, const char *name, const char *value, size_t size, int flags) {
    (void)path;
    (void)name;
    (void)value;
    (void)size;
    (void)flags;
    return -EOPNOTSUPP;
}

static int od_removexattr(const char *path, const char *name) {
    (void)path;
    (void)name;
    return -EOPNOTSUPP;
}

static int od_listxattr(const char *path, char *list, size_t size) {
    (void)path;
    static const char attrs[] =
        "user.onedrive.status\0"
        "user.onedrive.web_url\0"
        "user.onedrive.is_sharepoint\0"
        "user.onedrive.drive_id\0";
    size_t total = sizeof(attrs) - 1;
    if (size == 0) return (int)total;
    if (size < total) return -ERANGE;
    memcpy(list, attrs, total);
    return (int)total;
}

static const struct fuse_operations od_oper = {
    .init        = od_init,
    .getattr     = od_getattr,
    .access      = od_access,
    .readdir     = od_readdir,
    .open        = od_open,
    .create      = od_create,
    .read        = od_read,
    .write       = od_write,
    .truncate    = od_truncate,
    .fsync       = od_fsync,
    .flush       = od_flush,
    .release     = od_release,
    .mkdir       = od_mkdir,
    .unlink      = od_unlink,
    .rmdir       = od_rmdir,
    .rename      = od_rename,
    .chmod       = od_chmod,
    .chown       = od_chown,
    .utimens     = od_utimens,
    .statfs      = od_statfs,
    .getxattr    = od_getxattr,
    .setxattr    = od_setxattr,
    .removexattr = od_removexattr,
    .listxattr   = od_listxattr,
};

int onedrive_fuse_run(
    const char *mountpoint,
    int foreground,
    cb_getattr_t fn_getattr,
    cb_readdir_t fn_readdir,
    cb_hydrate_t fn_hydrate,
    cb_flush_t fn_flush,
    cb_mkdir_t fn_mkdir,
    cb_unlink_t fn_unlink,
    cb_rmdir_t fn_rmdir,
    cb_rename_t fn_rename,
    cb_utimens_t fn_utimens,
    cb_getxattr_t fn_getxattr,
    const char *cache_dir
) {
    od_ctx_t *ctx = (od_ctx_t *)calloc(1, sizeof(od_ctx_t));
    if (!ctx) return -ENOMEM;
    ctx->fn_getattr = fn_getattr;
    ctx->fn_readdir = fn_readdir;
    ctx->fn_hydrate = fn_hydrate;
    ctx->fn_flush = fn_flush;
    ctx->fn_mkdir = fn_mkdir;
    ctx->fn_unlink = fn_unlink;
    ctx->fn_rmdir = fn_rmdir;
    ctx->fn_rename = fn_rename;
    ctx->fn_utimens = fn_utimens;
    ctx->fn_getxattr = fn_getxattr;
    if (cache_dir && cache_dir[0] != '\0') {
        snprintf(ctx->cache_dir, sizeof(ctx->cache_dir), "%s", cache_dir);
    }

    g_fallback_ctx = *ctx;

    (void)foreground;
    char *argv[2];
    int argc = 0;
    argv[argc++] = (char *)"onedrive-linux-fuse";
    argv[argc] = NULL;

    /* fuse_loop(f) runs single-threaded for Python GIL safety without hijacking process signal handlers */
    struct fuse_args args = FUSE_ARGS_INIT(argc, argv);
    struct fuse *f = fuse_new(&args, &od_oper, sizeof(od_oper), ctx);
    if (!f) {
        fuse_opt_free_args(&args);
        free(ctx);
        return -1;
    }
    if (fuse_mount(f, mountpoint) != 0) {
        fuse_destroy(f);
        fuse_opt_free_args(&args);
        free(ctx);
        return -1;
    }
    int rc = fuse_loop(f);
    fuse_unmount(f);
    fuse_destroy(f);
    fuse_opt_free_args(&args);
    free(ctx);
    return rc;
}
