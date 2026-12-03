"""Small recorder-only HDF5 binding to the Jetson's existing system library.

No package installation. Files are standard HDF5, independently read by h5py.
API reference: https://support.hdfgroup.org/documentation/hdf5/latest/
Only extendible numeric arrays, opaque JPEG byte vectors and scalar attrs.
"""
import ctypes as C
import ctypes.util
from pathlib import Path
import threading

import numpy as np

I=C.c_longlong; U=C.c_ulonglong; P=C.c_void_p
_lib=C.CDLL(ctypes.util.find_library('hdf5_serial') or 'libhdf5_serial.so.103')
_lock=threading.RLock()
_thread=threading.local()


def bind(name,result,*arguments):
    function=getattr(_lib,name);function.restype=result;function.argtypes=list(arguments)
    return function


def checked(name,*args):
    with _lock:
        if not getattr(_thread,'error_handler_set',False):
            _lib.H5Eset_auto2(0,None,None)
            _thread.error_handler_set=True
        value=getattr(_lib,name)(*args)
        if value<0:raise OSError('HDF5 '+name+' failed')
        return value


bind('H5open',C.c_int)()
bind('H5Eset_auto2',C.c_int,I,P,P)
for name in ['H5Fclose','H5Dclose','H5Sclose','H5Pclose','H5Tclose','H5Aclose']:
    bind(name,C.c_int,I)
bind('H5Fcreate',I,C.c_char_p,C.c_uint,I,I);bind('H5Fopen',I,C.c_char_p,C.c_uint,I)
bind('H5Fflush',C.c_int,I,C.c_int);bind('H5Fget_vfd_handle',C.c_int,I,I,C.POINTER(P))
bind('H5Lexists',C.c_int,I,C.c_char_p,I)
bind('H5Pcreate',I,I);bind('H5Pset_create_intermediate_group',C.c_int,I,C.c_uint)
bind('H5Pset_chunk',C.c_int,I,C.c_int,C.POINTER(U))
bind('H5Screate',I,C.c_int);bind('H5Screate_simple',I,C.c_int,C.POINTER(U),C.POINTER(U))
bind('H5Sget_simple_extent_ndims',C.c_int,I)
bind('H5Sget_simple_extent_dims',C.c_int,I,C.POINTER(U),C.POINTER(U))
bind('H5Sselect_hyperslab',C.c_int,I,C.c_int,C.POINTER(U),C.POINTER(U),C.POINTER(U),C.POINTER(U))
bind('H5Dcreate2',I,I,C.c_char_p,I,I,I,I,I);bind('H5Dopen2',I,I,C.c_char_p,I)
bind('H5Dget_space',I,I);bind('H5Dget_type',I,I);bind('H5Dset_extent',C.c_int,I,C.POINTER(U))
bind('H5Dwrite',C.c_int,I,I,I,I,I,P);bind('H5Dread',C.c_int,I,I,I,I,I,P)
bind('H5Tvlen_create',I,I);bind('H5Tcopy',I,I)
bind('H5Tenum_create',I,I);bind('H5Tenum_insert',C.c_int,I,C.c_char_p,P)
bind('H5Tset_size',C.c_int,I,C.c_size_t);bind('H5Tset_cset',C.c_int,I,C.c_int)
bind('H5Tget_class',C.c_int,I);bind('H5Tget_size',C.c_size_t,I);bind('H5Tget_sign',C.c_int,I)
bind('H5Dvlen_reclaim',C.c_int,I,I,I,P);bind('H5free_memory',C.c_int,P)
bind('H5Aexists',C.c_int,I,C.c_char_p);bind('H5Adelete',C.c_int,I,C.c_char_p)
bind('H5Acreate2',I,I,C.c_char_p,I,I,I,I);bind('H5Aopen',I,I,C.c_char_p,I)
bind('H5Aget_type',I,I);bind('H5Awrite',C.c_int,I,I,P);bind('H5Aread',C.c_int,I,I,P)


def symbol(name):return I.in_dll(_lib,name).value
def dims(values):return (U*len(values))(*values)


class Vlen:
    def __init__(self,base):
        if np.dtype(base)!=np.dtype('uint8'):raise TypeError('Only byte vectors are supported')


class Hvl(C.Structure):
    _fields_=[('length',C.c_size_t),('data',P)]


def vlen_dtype(base):return Vlen(base)


def native_type(dtype):
    dtype=np.dtype(dtype)
    if dtype.kind=='b':
        global _bool_type
        with _lock:
            if '_bool_type' not in globals():
                _bool_type=checked('H5Tenum_create',symbol('H5T_NATIVE_SCHAR_g'))
                for name,value in [(b'FALSE',0),(b'TRUE',1)]:
                    item=C.c_byte(value);checked('H5Tenum_insert',_bool_type,name,C.cast(C.byref(item),P))
        return _bool_type
    names={'f4':'FLOAT','f8':'DOUBLE','i8':'LLONG','u8':'ULLONG',
           'i4':'INT','u4':'UINT','i2':'SHORT','u2':'USHORT','i1':'SCHAR','u1':'UCHAR','b1':'UCHAR'}
    return symbol('H5T_NATIVE_'+names[dtype.kind+str(dtype.itemsize)]+'_g')


def numpy_type(type_id):
    kind=checked('H5Tget_class',type_id)
    if kind==8:return np.dtype('bool')
    if kind==9:return Vlen('uint8')
    size=_lib.H5Tget_size(type_id)
    if kind==1:return np.dtype('f'+str(size))
    if kind==0:return np.dtype(('i' if _lib.H5Tget_sign(type_id) else 'u')+str(size))
    raise TypeError('Unsupported HDF5 numeric type')


class Attributes:
    def __init__(self,parent):self.parent=parent
    def __contains__(self,name):return _lib.H5Aexists(self.parent._id,str(name).encode())>0
    def get(self,name,default=None):return self[name] if name in self else default
    def update(self,*args,**kwargs):
        for name,value in dict(*args,**kwargs).items():self[name]=value
    def __setitem__(self,name,value):
        with _lock:
            encoded=str(name).encode()
            if name in self:checked('H5Adelete',self.parent._id,encoded)
            space=checked('H5Screate',0);owned_type=False
            if isinstance(value,str):
                type_id=checked('H5Tcopy',symbol('H5T_C_S1_g'));owned_type=True
                checked('H5Tset_size',type_id,C.c_size_t(-1).value);checked('H5Tset_cset',type_id,1)
                holder=C.c_char_p(value.encode('utf-8'));pointer=C.cast(C.byref(holder),P)
            else:
                array=np.asarray(value)
                if array.ndim:raise TypeError('Attributes must be scalar')
                type_id=native_type(array.dtype);pointer=P(array.ctypes.data)
            attr=None
            try:
                attr=checked('H5Acreate2',self.parent._id,encoded,type_id,space,0,0)
                checked('H5Awrite',attr,type_id,pointer)
            finally:
                if attr is not None:_lib.H5Aclose(attr)
                _lib.H5Sclose(space)
                if owned_type:_lib.H5Tclose(type_id)
    def __getitem__(self,name):
        with _lock:
            if name not in self:raise KeyError(name)
            attr=checked('H5Aopen',self.parent._id,str(name).encode(),0)
            type_id=checked('H5Aget_type',attr)
            try:
                if _lib.H5Tget_class(type_id)==3:
                    holder=C.c_char_p();checked('H5Aread',attr,type_id,C.cast(C.byref(holder),P))
                    try:return holder.value.decode('utf-8')
                    finally:_lib.H5free_memory(C.cast(holder,P))
                array=np.empty((),dtype=numpy_type(type_id))
                checked('H5Aread',attr,native_type(array.dtype),P(array.ctypes.data))
                return array.item()
            finally:_lib.H5Tclose(type_id);_lib.H5Aclose(attr)


class Dataset:
    def __init__(self,file,name,type_hint=None):
        self.file,self.name=file,name
        self._id=checked('H5Dopen2',file._id,str(name).encode(),0)
        self.attrs=Attributes(self)
        self._type=checked('H5Dget_type',self._id)
        self.dtype=type_hint or numpy_type(self._type)
    @property
    def shape(self):
        with _lock:
            space=checked('H5Dget_space',self._id)
            try:
                rank=checked('H5Sget_simple_extent_ndims',space);shape=dims([0]*rank)
                checked('H5Sget_simple_extent_dims',space,shape,None)
                return tuple(shape)
            finally:_lib.H5Sclose(space)
    def __len__(self):return self.shape[0]
    def resize(self,size,axis=0):
        shape=list(self.shape);shape[axis]=int(size)
        checked('H5Dset_extent',self._id,dims(shape))
    def selection(self,key):
        shape=self.shape
        if isinstance(key,(int,np.integer)):
            start=int(key);start=start+shape[0] if start<0 else start
            if not 0<=start<shape[0]:raise IndexError(key)
            return start,1,True
        if not isinstance(key,slice):raise TypeError('Only first-axis slices are supported')
        start,stop,step=key.indices(shape[0])
        if step!=1:raise ValueError('Only contiguous slices are supported')
        return start,max(0,stop-start),False
    def transfer(self,key,value=None,write=False):
        with _lock:
            start,count,scalar=self.selection(key)
            shape=(count,)+self.shape[1:]
            if count==0:return np.empty(shape,dtype=object if isinstance(self.dtype,Vlen) else self.dtype)
            file_space=checked('H5Dget_space',self._id)
            mem_space=checked('H5Screate_simple',len(shape),dims(shape),None)
            try:
                checked('H5Sselect_hyperslab',file_space,0,dims((start,)+(0,)*(len(shape)-1)),None,dims(shape),None)
                if isinstance(self.dtype,Vlen):
                    hvl=(Hvl*count)()
                    if write:
                        arrays=[np.ascontiguousarray(value,dtype='uint8').reshape(-1)] if scalar else [np.ascontiguousarray(v,dtype='uint8').reshape(-1) for v in value]
                        if len(arrays)!=count:raise ValueError('VLEN row count mismatch')
                        for i,a in enumerate(arrays):hvl[i]=Hvl(a.size,a.ctypes.data)
                        checked('H5Dwrite',self._id,self._type,mem_space,file_space,0,C.cast(hvl,P))
                        return
                    checked('H5Dread',self._id,self._type,mem_space,file_space,0,C.cast(hvl,P))
                    output=np.empty(count,dtype=object)
                    try:
                        for i,item in enumerate(hvl):output[i]=np.frombuffer(C.string_at(item.data,item.length),dtype='uint8').copy()
                    finally:checked('H5Dvlen_reclaim',self._type,mem_space,0,C.cast(hvl,P))
                else:
                    output=np.ascontiguousarray(value,dtype=self.dtype).reshape(shape) if write else np.empty(shape,dtype=self.dtype)
                    checked('H5Dwrite' if write else 'H5Dread',self._id,native_type(self.dtype),mem_space,file_space,0,P(output.ctypes.data))
                return output[0] if scalar else output
            finally:_lib.H5Sclose(mem_space);_lib.H5Sclose(file_space)
    def __getitem__(self,key):return self.transfer(key)
    def __setitem__(self,key,value):self.transfer(key,value,True)
    def write_jpeg_rows(self, start, rows):
        if not isinstance(self.dtype, Vlen):
            raise TypeError('JPEG rows require a VLEN byte dataset')
        self[start:start+len(rows)] = rows

    def __array__(self,dtype=None,copy=None):return np.asarray(self[:],dtype=dtype)
    def close(self):_lib.H5Tclose(self._type);_lib.H5Dclose(self._id)


class File:
    def __init__(self,path,mode='r'):
        self.path=Path(path);encoded=str(path).encode();self.datasets={}
        if mode=='x':self._id=checked('H5Fcreate',encoded,4,0,0)
        elif mode=='w':self._id=checked('H5Fcreate',encoded,2,0,0)
        elif mode=='a' and not self.path.exists():self._id=checked('H5Fcreate',encoded,4,0,0)
        else:self._id=checked('H5Fopen',encoded,0 if mode=='r' else 1,0)
        self.attrs=Attributes(self);self.id=self
    def get_vfd_handle(self):
        handle=P();checked('H5Fget_vfd_handle',self._id,0,C.byref(handle))
        return C.cast(handle,C.POINTER(C.c_int)).contents.value
    def __contains__(self,name):return _lib.H5Lexists(self._id,str(name).encode(),0)>0
    def get(self,name,default=None):return self[name] if name in self else default
    def __getitem__(self,name):
        if name not in self:raise KeyError(name)
        if name not in self.datasets:self.datasets[name]=Dataset(self,name)
        return self.datasets[name]
    def create_dataset(self,name,shape,maxshape=None,chunks=None,dtype='float64'):
        with _lock:
            shape=tuple(shape);maximum=tuple(U(-1).value if d is None else d for d in (maxshape or shape))
            space=checked('H5Screate_simple',len(shape),dims(shape),dims(maximum))
            lcpl=checked('H5Pcreate',symbol('H5P_CLS_LINK_CREATE_ID_g'))
            dcpl=checked('H5Pcreate',symbol('H5P_CLS_DATASET_CREATE_ID_g'))
            type_id=checked('H5Tvlen_create',native_type('uint8')) if isinstance(dtype,Vlen) else native_type(dtype)
            try:
                checked('H5Pset_create_intermediate_group',lcpl,1)
                chunk=chunks or (1,)+shape[1:]
                checked('H5Pset_chunk',dcpl,len(shape),dims(chunk))
                dataset=checked('H5Dcreate2',self._id,str(name).encode(),type_id,space,lcpl,dcpl,0)
                _lib.H5Dclose(dataset)
            finally:
                _lib.H5Sclose(space);_lib.H5Pclose(lcpl);_lib.H5Pclose(dcpl)
                if isinstance(dtype,Vlen):_lib.H5Tclose(type_id)
            result=Dataset(self,name,dtype if isinstance(dtype,Vlen) else np.dtype(dtype))
            self.datasets[name]=result
            return result
    def flush(self):checked('H5Fflush',self._id,1)
    def close(self):
        if self._id is None:return
        for dataset in self.datasets.values():dataset.close()
        self.datasets.clear();checked('H5Fclose',self._id);self._id=None
    def __enter__(self):return self
    def __exit__(self,*unused):self.close()
