/*
 * Native FUSE3 Bridge for OneDrive for Linux.
 * Connects libfuse3 to Python SyncEngine callbacks for on-demand hydration,
 * full folder sync, cross-site SharePoint mounts, multiple custom on-demand directory mounts,
 * and Dolphin xattr status queries.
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
#include <sys/types.h>
#include <unistd.h>

typedef int (*cb_getattr_t)(const char *path, int *is_dir, int64_t *size, double *mtime);
typedef int (*cb_readdir_t)(const char *path, char *out_buf, int buf_size);
typedef int (*cb_hydrate_t)(const char *path, int create_if_missing, char *local_path_out, int buf_size);
typedef int (*cb_flush_t)(const char *path, const char *local_path);
typedef int (*cb_mkdir_t)(const char *path);
typedef int (*cb_unlink_t)(const char *path);
typedef int (*cb_getxattr_t)(const char *path, const char *name, char *val_out, int buf_size);

typedef struct {
    cb_getattr_t fn_getattr;
    cb_readdir_t fn_readdir;
    cb_hydrate_t fn_hydrate;
    cb_flush_t fn_flush;
    cb_mkdir_t fn_mkdir;
    cb_unlink_t fn_unlink;
    cb_getxattr_t fn_getxattr;
} od_ctx_t;

static od_ctx_t g_fallback_ctx = {0};

typedef struct {
    int fd;
    int dirty;
    char local_path[4096];
} od_file_handle_t;

static void *od_init(struct fuse_conn_info *conn, struct fuse_config *cfg) {
    (void)conn;
    (void)cfg;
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
    (void)fi;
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

    stbuf->st_uid = getuid();
    stbuf->st_gid = getgid();
    stbuf->st_atim.tv_sec = (time_t)mtime;
    stbuf->st_mtim.tv_sec = (time_t)mtime;
    stbuf->st_ctim.tv_sec = (time_t)mtime;

    if (is_dir) {
        stbuf->st_mode = S_IFDIR | 0755;
        stbuf->st_nlink = 2;
        stbuf->st_size = 4096;
    } else {
        stbuf->st_mode = S_IFREG | 0644;
        stbuf->st_nlink = 1;
        stbuf->st_size = (off_t)size;
    }
    return 0;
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

    int open_flags = O_RDWR;
    if ((fi->flags & O_ACCMODE) == O_RDONLY) {
        open_flags = O_RDONLY;
    }
    int fd = open(local_path, open_flags);
    if (fd < 0 && open_flags == O_RDWR) {
        fd = open(local_path, O_RDONLY);
    }
    if (fd < 0) return -errno;

    od_file_handle_t *fh = (od_file_handle_t *)calloc(1, sizeof(od_file_handle_t));
    fh->fd = fd;
    fh->dirty = 0;
    strncpy(fh->local_path, local_path, sizeof(fh->local_path) - 1);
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
    fh->fd = fd;
    fh->dirty = 1;
    strncpy(fh->local_path, local_path, sizeof(fh->local_path) - 1);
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
    if (ctx->fn_flush) ctx->fn_flush(path, local_path);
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
    if (!ctx || !ctx->fn_unlink) return -ENOSYS;
    return ctx->fn_unlink(path);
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
    .init      = od_init,
    .getattr   = od_getattr,
    .readdir   = od_readdir,
    .open      = od_open,
    .create    = od_create,
    .read      = od_read,
    .write     = od_write,
    .truncate  = od_truncate,
    .flush     = od_flush,
    .release   = od_release,
    .mkdir     = od_mkdir,
    .unlink    = od_unlink,
    .rmdir     = od_rmdir,
    .getxattr  = od_getxattr,
    .listxattr = od_listxattr,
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
    cb_getxattr_t fn_getxattr
) {
    od_ctx_t *ctx = (od_ctx_t *)calloc(1, sizeof(od_ctx_t));
    if (!ctx) return -ENOMEM;
    ctx->fn_getattr = fn_getattr;
    ctx->fn_readdir = fn_readdir;
    ctx->fn_hydrate = fn_hydrate;
    ctx->fn_flush = fn_flush;
    ctx->fn_mkdir = fn_mkdir;
    ctx->fn_unlink = fn_unlink;
    ctx->fn_getxattr = fn_getxattr;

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
