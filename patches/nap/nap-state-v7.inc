// SPDX-License-Identifier: GPL-2.0
/* Included by nap.c after nap_cpus. The device moves the persistent
 * coefficients, not counters, hardware calibration or an in-flight plan.
 * Every wire field has a fixed size; a different model needs a new magic.
 */
struct nap_state_io {
	struct nap_state_record rec;
	int cpu;
	int status;
	bool write;
};

static bool nap_state_ready;

static void nap_state_on_cpu(void *arg)
{
	struct nap_state_io *io = arg;
	struct nap_cpu *d = nap_cpus[io->cpu];
	struct nap_model *m = &d->m;

	if (io->write) {
		d->saved = io->rec;
		d->state_pending = true;
		return;
	}
	if (d->state_pending) {
		/* Do not report a queued buffer as applied. A later read can
		 * confirm the model only after this CPU plans an idle period. */
		io->status = -EAGAIN;
		return;
	}
	if (!m->inited) {
		io->status = -ENODATA;
		return;
	}
	memcpy(io->rec.magic, "NAPMOD07", 8);
	memcpy(io->rec.w1, m->W1, sizeof(m->W1));
	memcpy(io->rec.b1, m->b1, sizeof(m->b1));
	memcpy(io->rec.w2, m->W2, sizeof(m->W2));
	memcpy(io->rec.b2, m->b2, sizeof(m->b2));
	memcpy(io->rec.wl, m->Wl, sizeof(m->Wl));
	memcpy(io->rec.bl, m->bl, sizeof(m->bl));
}

static void nap_state_apply(struct nap_cpu *d, const struct nap_fpu_ops *ops,
			    unsigned int cpu)
{
	const struct nap_state_record *rec = &d->saved;
	struct nap_model *m = &d->m;

	/* Idle governor select operates on this CPU with IRQs disabled. This
	 * serializes it against snapshots submitted via the same CPU's IPI. */
	lockdep_assert_irqs_disabled();
	if (!d->state_pending)
		return;
	d->state_pending = false;
	if (!m->inited || !memcmp(rec->magic, "NAPRST07", 8))
		ops->init(m, cpu * 2654435761u + 1);
	if (!memcmp(rec->magic, "NAPMOD07", 8)) {
		memcpy(m->W1, rec->w1, sizeof(m->W1));
		memcpy(m->b1, rec->b1, sizeof(m->b1));
		memcpy(m->W2, rec->w2, sizeof(m->W2));
		memcpy(m->b2, rec->b2, sizeof(m->b2));
		memcpy(m->Wl, rec->wl, sizeof(m->Wl));
		memcpy(m->bl, rec->bl, sizeof(m->bl));
	}
	m->cache.valid = false;
	d->have_end = false;
}

static bool nap_state_valid(const struct nap_state_record *rec)
{
	const u8 *bytes = (const u8 *)rec;
	size_t i;
	bool reset = !memcmp(rec->magic, "NAPRST07", 8);

	if (!reset && memcmp(rec->magic, "NAPMOD07", 8))
		return false;
	for (i = sizeof(rec->magic); i < sizeof(*rec); i += sizeof(u32)) {
		u32 bits = get_unaligned_le32(bytes + i);

		/* Compare the IEEE754 magnitude as bits. Reject Inf/NaN and
		 * outliers without performing floating-point work in syscalls. */
		if (reset ? bits != 0 : (bits & 0x7fffffff) > 0x44800000)
			return false;
	}
	return true;
}

static ssize_t nap_state_transfer(char __user *buf, size_t count, loff_t *ppos,
				  bool write)
{
	const size_t stride = sizeof(struct nap_state_record);
	struct nap_state_io *io;
	u64 offset;
	int ret;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	if (*ppos < 0 || count != stride)
		return -EINVAL;
	offset = *ppos;
	if (offset % stride || offset / stride >= nr_cpu_ids)
		return -EINVAL;

	io = kzalloc(sizeof(*io), GFP_KERNEL);
	if (!io)
		return -ENOMEM;
	io->cpu = offset / stride;
	io->write = write;
	if (write && copy_from_user(&io->rec, buf, stride)) {
		ret = -EFAULT;
		goto out;
	}
	if (write && !nap_state_valid(&io->rec)) {
		ret = -EINVAL;
		goto out;
	}

	cpus_read_lock();
	ret = cpu_online(io->cpu) ? smp_call_function_single(io->cpu,
		      nap_state_on_cpu, io, 1) : -ENODEV;
	cpus_read_unlock();
	if (!ret)
		ret = io->status;
	if (!ret && !write && copy_to_user(buf, &io->rec, stride))
		ret = -EFAULT;
	if (!ret) {
		*ppos += stride;
		ret = stride;
	}
out:
	kfree(io);
	return ret;
}

static ssize_t nap_state_read(struct file *f, char __user *buf, size_t n, loff_t *off)
{
	return nap_state_transfer(buf, n, off, false);
}

static ssize_t nap_state_write(struct file *f, const char __user *buf, size_t n, loff_t *off)
{
	return nap_state_transfer((char __user *)buf, n, off, true);
}

static loff_t nap_state_seek(struct file *f, loff_t off, int whence)
{
	return fixed_size_llseek(f, off, whence,
				(u64)nr_cpu_ids * sizeof(struct nap_state_record));
}

static const struct file_operations nap_state_fops = {
	.llseek = nap_state_seek,
	.read = nap_state_read,
	.write = nap_state_write,
};

static struct miscdevice nap_state_device = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "nap-model-state",
	.fops = &nap_state_fops,
	.mode = 0600,
};

static int __init nap_state_register(void)
{
	if (!nap_state_ready)
		return 0;
	return misc_register(&nap_state_device);
}
late_initcall(nap_state_register);
