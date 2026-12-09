import os

class MultipartStream:
    """
    Envolve um arquivo físico e seus limites (Boundary/Headers) em um Stream contínuo.
    Permite que a biblioteca `requests` faça o upload via streaming nativo usando Content-Length,
    evitando o uso problemático de `Transfer-Encoding: chunked` em arquivos pesados.
    """
    def __init__(self, filepath, boundary, filename=None):
        self.filepath = filepath
        self.filename = filename or os.path.basename(filepath)
        self.boundary = boundary
        self.head = f'--{self.boundary}\r\nContent-Disposition: form-data; name="file"; filename="{self.filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode('utf-8')
        self.tail = f'\r\n--{self.boundary}--\r\n'.encode('utf-8')
        self.file = open(self.filepath, 'rb')
        self.file_size = os.path.getsize(self.filepath)
        self.state = 0
        self.head_pos = 0
        self.tail_pos = 0

    def read(self, size=-1):
        if size == -1:
            res = b''
            if self.state == 0:
                res += self.head[self.head_pos:]
                self.state = 1
            if self.state == 1:
                res += self.file.read()
                self.file.close()
                self.state = 2
            if self.state == 2:
                res += self.tail[self.tail_pos:]
                self.state = 3
            return res

        res = b''
        while size > 0 and self.state < 3:
            if self.state == 0:
                chunk = self.head[self.head_pos : self.head_pos + size]
                res += chunk
                self.head_pos += len(chunk)
                size -= len(chunk)
                if self.head_pos >= len(self.head):
                    self.state = 1
            elif self.state == 1:
                chunk = self.file.read(size)
                if not chunk:
                    self.state = 2
                    self.file.close()
                else:
                    res += chunk
                    size -= len(chunk)
            elif self.state == 2:
                chunk = self.tail[self.tail_pos : self.tail_pos + size]
                res += chunk
                self.tail_pos += len(chunk)
                size -= len(chunk)
                if self.tail_pos >= len(self.tail):
                    self.state = 3
        return res

    def __len__(self):
        return len(self.head) + self.file_size + len(self.tail)
        
    def close(self):
        if hasattr(self, 'file') and not self.file.closed:
            self.file.close()