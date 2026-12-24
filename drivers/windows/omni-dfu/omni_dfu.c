/*
 * omni_dfu.c - KMDF USB DFU function driver for omni devices.
 *
 * The driver only performs single USB control transfers for DFU class
 * requests. DFU state polling and DfuSe block handling live in omni-backend.
 */

#include <ntddk.h>
#include <usb.h>
#include <wdf.h>
#include <wdfusb.h>
#include <stddef.h>

#define OMNI_DFU_IOCTL_GET_INFO    CTL_CODE(FILE_DEVICE_UNKNOWN, 0x800, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_GET_STATUS  CTL_CODE(FILE_DEVICE_UNKNOWN, 0x801, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_GET_STATE   CTL_CODE(FILE_DEVICE_UNKNOWN, 0x802, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_CLR_STATUS  CTL_CODE(FILE_DEVICE_UNKNOWN, 0x803, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_ABORT       CTL_CODE(FILE_DEVICE_UNKNOWN, 0x804, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_DETACH      CTL_CODE(FILE_DEVICE_UNKNOWN, 0x805, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_DNLOAD      CTL_CODE(FILE_DEVICE_UNKNOWN, 0x806, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define OMNI_DFU_IOCTL_UPLOAD      CTL_CODE(FILE_DEVICE_UNKNOWN, 0x807, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define DFU_REQ_DETACH    0x00
#define DFU_REQ_DNLOAD    0x01
#define DFU_REQ_UPLOAD    0x02
#define DFU_REQ_GETSTATUS 0x03
#define DFU_REQ_CLRSTATUS 0x04
#define DFU_REQ_GETSTATE  0x05
#define DFU_REQ_ABORT     0x06

#define OMNI_DFU_MAX_TRANSFER 1024
#define OMNI_DFU_LAYOUT_MAX   256

/* {3D1B2C4A-5E6F-4A7B-8C9D-0E1F2A3B4C5D} */
static const GUID OmniDfuInterfaceGuid = {
	0x3d1b2c4a, 0x5e6f, 0x4a7b, {0x8c, 0x9d, 0x0e, 0x1f, 0x2a, 0x3b, 0x4c, 0x5d}
};

typedef struct _OMNI_DFU_GET_INFO {
	ULONG Size;
	USHORT Vid;
	USHORT Pid;
	UCHAR InterfaceNumber;
	UCHAR Protocol;
	UCHAR Attributes;
	UCHAR Reserved;
	USHORT TransferSize;
	USHORT BcdDfuVersion;
	ULONG LayoutLength;
	CHAR Layout[OMNI_DFU_LAYOUT_MAX];
} OMNI_DFU_GET_INFO, *POMNI_DFU_GET_INFO;

typedef struct _OMNI_DFU_DETACH_IN {
	ULONG TimeoutMs;
} OMNI_DFU_DETACH_IN, *POMNI_DFU_DETACH_IN;

typedef struct _OMNI_DFU_DNLOAD_IN {
	ULONG Block;
	ULONG Length;
	UCHAR Data[1];
} OMNI_DFU_DNLOAD_IN, *POMNI_DFU_DNLOAD_IN;

typedef struct _OMNI_DFU_UPLOAD_IN {
	ULONG Block;
	ULONG Length;
} OMNI_DFU_UPLOAD_IN, *POMNI_DFU_UPLOAD_IN;

typedef struct _OMNI_DFU_UPLOAD_OUT {
	ULONG Length;
	UCHAR Data[1];
} OMNI_DFU_UPLOAD_OUT, *POMNI_DFU_UPLOAD_OUT;

typedef struct _DEVICE_CONTEXT {
	WDFUSBDEVICE UsbDevice;
	UCHAR InterfaceNumber;
	UCHAR Protocol;
	UCHAR Attributes;
	UCHAR InterfaceStringIndex;
	USHORT DetachTimeout;
	USHORT TransferSize;
	USHORT BcdDfuVersion;
	USHORT Vid;
	USHORT Pid;
	CHAR Layout[OMNI_DFU_LAYOUT_MAX];
	UCHAR ConfigDescriptor[512];
} DEVICE_CONTEXT, *PDEVICE_CONTEXT;

WDF_DECLARE_CONTEXT_TYPE_WITH_NAME(DEVICE_CONTEXT, OmniDfuGetContext)

static NTSTATUS OmniDfuSendClass(PDEVICE_CONTEXT ctx, BOOLEAN device_to_host, UCHAR request,
				 USHORT value, PVOID buffer, USHORT length, PULONG transferred)
{
	WDF_USB_CONTROL_SETUP_PACKET setup;
	WDF_MEMORY_DESCRIPTOR memory;
	WDF_REQUEST_SEND_OPTIONS options;
	ULONG dummy = 0U;
	NTSTATUS status;

	WDF_USB_CONTROL_SETUP_PACKET_INIT_CLASS(
		&setup, device_to_host ? BmRequestDeviceToHost : BmRequestToDevice,
		BmRequestToInterface, request, value, ctx->InterfaceNumber);
	setup.Packet.wLength = length;

	WDF_REQUEST_SEND_OPTIONS_INIT(&options, WDF_REQUEST_SEND_OPTION_TIMEOUT);
	options.Timeout = -100000000LL;

	if ((buffer != NULL) && (length != 0U)) {
		WDF_MEMORY_DESCRIPTOR_INIT_BUFFER(&memory, buffer, length);
	}
	status = WdfUsbTargetDeviceSendControlTransferSynchronously(
		ctx->UsbDevice, WDF_NO_HANDLE, &options, &setup,
		((buffer != NULL) && (length != 0U)) ? &memory : NULL,
		(transferred != NULL) ? transferred : &dummy);
	return status;
}

static NTSTATUS OmniDfuGetString(PDEVICE_CONTEXT ctx, UCHAR index)
{
	WDF_USB_CONTROL_SETUP_PACKET setup;
	WDF_MEMORY_DESCRIPTOR memory;
	WDF_REQUEST_SEND_OPTIONS options;
	UCHAR buffer[255];
	ULONG transferred = 0U;
	NTSTATUS status;
	ULONG out = 0U;

	RtlZeroMemory(ctx->Layout, sizeof(ctx->Layout));
	if (index == 0U) {
		return STATUS_SUCCESS;
	}
	WDF_USB_CONTROL_SETUP_PACKET_INIT(&setup, BmRequestDeviceToHost, BmRequestToDevice,
					  0x06, (USHORT)((0x03U << 8) | index), 0x0409U);
	setup.Packet.wLength = (USHORT)sizeof(buffer);
	WDF_REQUEST_SEND_OPTIONS_INIT(&options, WDF_REQUEST_SEND_OPTION_TIMEOUT);
	options.Timeout = -100000000LL;
	WDF_MEMORY_DESCRIPTOR_INIT_BUFFER(&memory, buffer, sizeof(buffer));
	status = WdfUsbTargetDeviceSendControlTransferSynchronously(
		ctx->UsbDevice, WDF_NO_HANDLE, &options, &setup, &memory, &transferred);
	if (!NT_SUCCESS(status)) {
		return status;
	}
	if ((transferred < 4U) || (buffer[0] < 4U) || (buffer[1] != 0x03U)) {
		return STATUS_DEVICE_CONFIGURATION_ERROR;
	}
	for (ULONG i = 2U; (i + 1U) < transferred && (i + 1U) < buffer[0]; i += 2U) {
		WCHAR ch = (WCHAR)(buffer[i] | ((WCHAR)buffer[i + 1U] << 8));
		if (ch == 0U) {
			break;
		}
		if (out + 1U >= sizeof(ctx->Layout)) {
			break;
		}
		ctx->Layout[out++] = (ch < 0x80U) ? (CHAR)ch : '?';
	}
	ctx->Layout[out] = '\0';
	return STATUS_SUCCESS;
}

static NTSTATUS OmniDfuParseDescriptors(PDEVICE_CONTEXT ctx)
{
	USHORT len = (USHORT)sizeof(ctx->ConfigDescriptor);
	NTSTATUS status;
	USB_DEVICE_DESCRIPTOR device_desc;
	const UCHAR *config = ctx->ConfigDescriptor;
	USHORT total;
	USHORT off = 0U;
	BOOLEAN found_interface = FALSE;
	BOOLEAN found_functional = FALSE;

	WdfUsbTargetDeviceGetDeviceDescriptor(ctx->UsbDevice, &device_desc);
	ctx->Vid = device_desc.idVendor;
	ctx->Pid = device_desc.idProduct;

	status = WdfUsbTargetDeviceRetrieveConfigDescriptor(ctx->UsbDevice,
							    ctx->ConfigDescriptor, &len);
	if (!NT_SUCCESS(status) || (len < 9U)) {
		return NT_SUCCESS(status) ? STATUS_DEVICE_CONFIGURATION_ERROR : status;
	}
	total = (USHORT)(config[2] | ((USHORT)config[3] << 8));
	if ((total < 9U) || (total > len)) {
		total = len;
	}
	while ((off + 2U) <= total) {
		UCHAR dlen = config[off];
		UCHAR dtype = config[off + 1U];

		if ((dlen < 2U) || ((off + dlen) > total)) {
			break;
		}
		if (dtype == 0x04U) {
			if (dlen < 9U) {
				return STATUS_DEVICE_CONFIGURATION_ERROR;
			}
			if (!found_interface) {
				if ((config[off + 5U] == 0xFEU) && (config[off + 6U] == 0x01U) &&
				    ((config[off + 7U] == 0x01U) || (config[off + 7U] == 0x02U))) {
					ctx->InterfaceNumber = config[off + 2U];
					ctx->Protocol = config[off + 7U];
					ctx->InterfaceStringIndex = config[off + 8U];
					found_interface = TRUE;
				}
			} else if (config[off + 2U] != ctx->InterfaceNumber) {
				break;
			}
		} else if (found_interface && (dtype == 0x21U)) {
			if (dlen < 9U) {
				return STATUS_DEVICE_CONFIGURATION_ERROR;
			}
			ctx->Attributes = config[off + 2U];
			ctx->DetachTimeout = (USHORT)(config[off + 3U] |
						      ((USHORT)config[off + 4U] << 8));
			ctx->TransferSize = (USHORT)(config[off + 5U] |
						     ((USHORT)config[off + 6U] << 8));
			ctx->BcdDfuVersion = (USHORT)(config[off + 7U] |
						      ((USHORT)config[off + 8U] << 8));
			found_functional = TRUE;
			break;
		}
		off = (USHORT)(off + dlen);
	}
	if (!found_interface || !found_functional) {
		return STATUS_DEVICE_CONFIGURATION_ERROR;
	}
	if ((ctx->TransferSize == 0U) || (ctx->TransferSize > OMNI_DFU_MAX_TRANSFER)) {
		return STATUS_DEVICE_CONFIGURATION_ERROR;
	}
	status = OmniDfuGetString(ctx, ctx->InterfaceStringIndex);
	return status;
}

static NTSTATUS OmniDfuEvtDevicePrepareHardware(WDFDEVICE device, WDFCMRESLIST resources_raw,
						WDFCMRESLIST resources_translated)
{
	PDEVICE_CONTEXT ctx = OmniDfuGetContext(device);
	NTSTATUS status;

	UNREFERENCED_PARAMETER(resources_raw);
	UNREFERENCED_PARAMETER(resources_translated);
	status = WdfUsbTargetDeviceCreate(device, WDF_NO_OBJECT_ATTRIBUTES, &ctx->UsbDevice);
	if (!NT_SUCCESS(status)) {
		return status;
	}
	return OmniDfuParseDescriptors(ctx);
}

static NTSTATUS OmniDfuEvtDeviceReleaseHardware(WDFDEVICE device, WDFCMRESLIST resources_translated)
{
	UNREFERENCED_PARAMETER(device);
	UNREFERENCED_PARAMETER(resources_translated);
	return STATUS_SUCCESS;
}

static VOID OmniDfuEvtIoDeviceControl(WDFQUEUE queue, WDFREQUEST request, size_t output_length,
				      size_t input_length, ULONG ioctl)
{
	WDFDEVICE device = WdfIoQueueGetDevice(queue);
	PDEVICE_CONTEXT ctx = OmniDfuGetContext(device);
	NTSTATUS status = STATUS_INVALID_DEVICE_REQUEST;
	ULONG info = 0U;
	PVOID in_buf = NULL;
	PVOID out_buf = NULL;
	size_t in_len = 0U;
	size_t out_len = 0U;
	ULONG transferred = 0U;

	UNREFERENCED_PARAMETER(output_length);
	UNREFERENCED_PARAMETER(input_length);

	switch (ioctl) {
	case OMNI_DFU_IOCTL_GET_INFO: {
		POMNI_DFU_GET_INFO info_out = NULL;

		status = WdfRequestRetrieveOutputBuffer(request, sizeof(*info_out), &out_buf,
							&out_len);
		if (!NT_SUCCESS(status)) {
			break;
		}
		info_out = (POMNI_DFU_GET_INFO)out_buf;
		RtlZeroMemory(info_out, sizeof(*info_out));
		info_out->Size = sizeof(*info_out);
		info_out->Vid = ctx->Vid;
		info_out->Pid = ctx->Pid;
		info_out->InterfaceNumber = ctx->InterfaceNumber;
		info_out->Protocol = ctx->Protocol;
		info_out->Attributes = ctx->Attributes;
		info_out->TransferSize = ctx->TransferSize;
		info_out->BcdDfuVersion = ctx->BcdDfuVersion;
		info_out->LayoutLength = (ULONG)(strlen(ctx->Layout) + 1U);
		RtlCopyMemory(info_out->Layout, ctx->Layout, info_out->LayoutLength);
		info = sizeof(*info_out);
		status = STATUS_SUCCESS;
		break;
	}
	case OMNI_DFU_IOCTL_GET_STATUS:
		status = WdfRequestRetrieveOutputBuffer(request, 6U, &out_buf, &out_len);
		if (NT_SUCCESS(status)) {
			status = OmniDfuSendClass(ctx, TRUE, DFU_REQ_GETSTATUS, 0U, out_buf, 6U,
						  &transferred);
			info = transferred;
		}
		break;
	case OMNI_DFU_IOCTL_GET_STATE:
		status = WdfRequestRetrieveOutputBuffer(request, 1U, &out_buf, &out_len);
		if (NT_SUCCESS(status)) {
			status = OmniDfuSendClass(ctx, TRUE, DFU_REQ_GETSTATE, 0U, out_buf, 1U,
						  &transferred);
			info = transferred;
		}
		break;
	case OMNI_DFU_IOCTL_CLR_STATUS:
		status = OmniDfuSendClass(ctx, FALSE, DFU_REQ_CLRSTATUS, 0U, NULL, 0U, &transferred);
		break;
	case OMNI_DFU_IOCTL_ABORT:
		status = OmniDfuSendClass(ctx, FALSE, DFU_REQ_ABORT, 0U, NULL, 0U, &transferred);
		break;
	case OMNI_DFU_IOCTL_DETACH: {
		POMNI_DFU_DETACH_IN detach_in = NULL;

		status = WdfRequestRetrieveInputBuffer(request, sizeof(*detach_in), &in_buf,
						       &in_len);
		if (!NT_SUCCESS(status)) {
			break;
		}
		detach_in = (POMNI_DFU_DETACH_IN)in_buf;
		status = OmniDfuSendClass(ctx, FALSE, DFU_REQ_DETACH,
					  (USHORT)detach_in->TimeoutMs, NULL, 0U, &transferred);
		break;
	}
	case OMNI_DFU_IOCTL_DNLOAD: {
		POMNI_DFU_DNLOAD_IN dnload_in = NULL;

		status = WdfRequestRetrieveInputBuffer(request, sizeof(*dnload_in), &in_buf,
						       &in_len);
		if (!NT_SUCCESS(status)) {
			break;
		}
		dnload_in = (POMNI_DFU_DNLOAD_IN)in_buf;
		if ((dnload_in->Length > ctx->TransferSize) ||
		    (dnload_in->Length > (in_len - offsetof(OMNI_DFU_DNLOAD_IN, Data)))) {
			status = STATUS_INVALID_PARAMETER;
			break;
		}
		status = OmniDfuSendClass(ctx, FALSE, DFU_REQ_DNLOAD, (USHORT)dnload_in->Block,
					  (dnload_in->Length != 0U) ? dnload_in->Data : NULL,
					  (USHORT)dnload_in->Length, &transferred);
		break;
	}
	case OMNI_DFU_IOCTL_UPLOAD: {
		POMNI_DFU_UPLOAD_IN upload_in = NULL;
		POMNI_DFU_UPLOAD_OUT upload_out = NULL;

		status = WdfRequestRetrieveInputBuffer(request, sizeof(*upload_in), &in_buf,
						       &in_len);
		if (!NT_SUCCESS(status)) {
			break;
		}
		upload_in = (POMNI_DFU_UPLOAD_IN)in_buf;
		if ((upload_in->Length > ctx->TransferSize) ||
		    (upload_in->Length > (OMNI_DFU_MAX_TRANSFER + 16U))) {
			status = STATUS_INVALID_PARAMETER;
			break;
		}
		status = WdfRequestRetrieveOutputBuffer(
			request, sizeof(OMNI_DFU_UPLOAD_OUT) + upload_in->Length,
			&out_buf, &out_len);
		if (!NT_SUCCESS(status)) {
			break;
		}
		upload_out = (POMNI_DFU_UPLOAD_OUT)out_buf;
		upload_out->Length = 0U;
		if (upload_in->Length != 0U) {
			status = OmniDfuSendClass(ctx, TRUE, DFU_REQ_UPLOAD,
						  (USHORT)upload_in->Block, upload_out->Data,
						  (USHORT)upload_in->Length, &transferred);
			if (NT_SUCCESS(status)) {
				upload_out->Length = transferred;
				info = (ULONG)(offsetof(OMNI_DFU_UPLOAD_OUT, Data) + transferred);
			}
		} else {
			status = OmniDfuSendClass(ctx, TRUE, DFU_REQ_UPLOAD,
						  (USHORT)upload_in->Block, NULL, 0U, &transferred);
			info = (ULONG)offsetof(OMNI_DFU_UPLOAD_OUT, Data);
		}
		break;
	}
	default:
		break;
	}
	WdfRequestCompleteWithInformation(request, status, info);
}

static NTSTATUS OmniDfuEvtDeviceAdd(WDFDRIVER driver, PWDFDEVICE_INIT device_init)
{
	WDF_OBJECT_ATTRIBUTES attributes;
	WDFDEVICE device;
	PDEVICE_CONTEXT ctx;
	WDF_IO_QUEUE_CONFIG queue_config;
	NTSTATUS status;

	UNREFERENCED_PARAMETER(driver);
	WdfDeviceInitSetIoType(device_init, WdfDeviceIoBuffered);
	WDF_OBJECT_ATTRIBUTES_INIT_CONTEXT_TYPE(&attributes, DEVICE_CONTEXT);
	status = WdfDeviceCreate(&device_init, &attributes, &device);
	if (!NT_SUCCESS(status)) {
		return status;
	}
	ctx = OmniDfuGetContext(device);
	RtlZeroMemory(ctx, sizeof(*ctx));
	status = WdfDeviceCreateDeviceInterface(device, &OmniDfuInterfaceGuid, NULL);
	if (!NT_SUCCESS(status)) {
		return status;
	}
	WDF_IO_QUEUE_CONFIG_INIT_DEFAULT_QUEUE(&queue_config, WdfIoQueueDispatchSequential);
	queue_config.EvtIoDeviceControl = OmniDfuEvtIoDeviceControl;
	return WdfIoQueueCreate(device, &queue_config, WDF_NO_OBJECT_ATTRIBUTES, WDF_NO_HANDLE);
}

NTSTATUS DriverEntry(PDRIVER_OBJECT driver, PUNICODE_STRING registry_path)
{
	WDF_DRIVER_CONFIG config;
	NTSTATUS status;

	WDF_DRIVER_CONFIG_INIT(&config, OmniDfuEvtDeviceAdd);
	status = WdfDriverCreate(driver, registry_path, WDF_NO_OBJECT_ATTRIBUTES, &config,
				 WDF_NO_HANDLE);
	return status;
}
